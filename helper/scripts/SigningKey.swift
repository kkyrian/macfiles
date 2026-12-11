import Darwin
import Foundation
import Security

private let label = "MacFiles Release"
private let tag = Data("org.macfiles.eventkit.release".utf8)

private struct KeyError: Error {
    let operation: String
    let status: OSStatus

    var description: String {
        let detail = SecCopyErrorMessageString(status, nil) as String? ?? "OSStatus \(status)"
        return "\(operation): \(detail)"
    }
}

private func check(_ status: OSStatus, _ operation: String) throws {
    if status != errSecSuccess { throw KeyError(operation: operation, status: status) }
}

// The certificate contains only the public key. Security.framework creates
// and uses the persistent private key inside the login keychain.
private func der(_ type: UInt8, _ contents: Data) -> Data {
    let count = contents.count
    if count < 128 { return Data([type, UInt8(count)]) + contents }
    var remaining = count
    var length: [UInt8] = []
    while remaining > 0 {
        length.insert(UInt8(remaining & 0xff), at: 0)
        remaining >>= 8
    }
    return Data([type, 0x80 | UInt8(length.count)] + length) + contents
}

private func sequence(_ values: Data...) -> Data { der(0x30, values.reduce(Data(), +)) }
private func oid(_ bytes: UInt8...) -> Data { der(0x06, Data(bytes)) }
private func bitString(_ bytes: Data, unusedBits: UInt8 = 0) -> Data {
    der(0x03, Data([unusedBits]) + bytes)
}

private func certificate(for privateKey: SecKey) throws -> SecCertificate {
    let sha256RSA = sequence(oid(0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 1, 1, 11), der(5, Data()))
    let rsa = sequence(oid(0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 1, 1, 1), der(5, Data()))
    let name = sequence(der(0x31, sequence(oid(0x55, 4, 3), der(0x0c, Data(label.utf8)))))
    var serial = [UInt8](repeating: 0, count: 16)
    try check(SecRandomCopyBytes(kSecRandomDefault, serial.count, &serial), "Generate certificate serial")
    serial[0] = (serial[0] & 0x7f) | 0x01

    let time = DateFormatter()
    time.calendar = Calendar(identifier: .gregorian)
    time.locale = Locale(identifier: "en_US_POSIX")
    time.timeZone = TimeZone(secondsFromGMT: 0)
    func certificateTime(_ date: Date) -> Data {
        let year = time.calendar.component(.year, from: date)
        if (1950..<2050).contains(year) {
            time.dateFormat = "yyMMddHHmmss'Z'"
            return der(0x17, Data(time.string(from: date).utf8))
        }
        time.dateFormat = "yyyyMMddHHmmss'Z'"
        return der(0x18, Data(time.string(from: date).utf8))
    }
    let now = Date()
    let validity = sequence(certificateTime(now), certificateTime(now.addingTimeInterval(3650 * 86_400)))

    var failure: Unmanaged<CFError>?
    guard let publicKey = SecKeyCopyPublicKey(privateKey),
          let bytes = SecKeyCopyExternalRepresentation(publicKey, &failure) else {
        throw failure?.takeRetainedValue() as Error? ?? KeyError(operation: "Read public key", status: errSecInternalError)
    }
    let critical = der(1, Data([0xff]))
    let extensions = sequence(
        sequence(oid(0x55, 0x1d, 0x13), critical, der(4, sequence())), // CA:FALSE
        sequence(oid(0x55, 0x1d, 0x0f), critical, der(4, bitString(Data([0x80]), unusedBits: 7))),
        sequence(oid(0x55, 0x1d, 0x25), critical, der(4, sequence(
            oid(0x2b, 6, 1, 5, 5, 7, 3, 3) // Code signing
        )))
    )
    let tbs = sequence(
        der(0xa0, der(2, Data([2]))), der(2, Data(serial)), sha256RSA, name, validity, name,
        sequence(rsa, bitString(bytes as Data)), der(0xa3, extensions)
    )
    guard let signature = SecKeyCreateSignature(privateKey, .rsaSignatureMessagePKCS1v15SHA256, tbs as CFData, &failure) else {
        throw failure?.takeRetainedValue() as Error? ?? KeyError(operation: "Sign certificate", status: errSecInternalError)
    }
    guard let cert = SecCertificateCreateWithData(nil, sequence(tbs, sha256RSA, bitString(signature as Data)) as CFData) else {
        throw KeyError(operation: "Decode generated certificate", status: errSecDecode)
    }
    return cert
}

private func signingKey(in keychain: SecKeychain) throws -> SecKey {
    var existing: CFTypeRef?
    let status = SecItemCopyMatching([
        kSecClass: kSecClassKey,
        kSecAttrApplicationTag: tag,
        kSecAttrKeyClass: kSecAttrKeyClassPrivate,
        kSecMatchSearchList: [keychain],
        kSecReturnRef: true,
    ] as CFDictionary, &existing)
    if status == errSecSuccess { return existing as! SecKey }
    if status != errSecItemNotFound { try check(status, "Find project key") }

    var creator: SecTrustedApplication?
    var codesign: SecTrustedApplication?
    try check(SecTrustedApplicationCreateFromPath(nil, &creator), "Identify key creator")
    try check(SecTrustedApplicationCreateFromPath("/usr/bin/codesign", &codesign), "Identify codesign")
    var access: SecAccess?
    try check(SecAccessCreate(label as CFString, [creator!, codesign!] as CFArray, &access), "Set project key access")
    var failure: Unmanaged<CFError>?
    guard let key = SecKeyCreateRandomKey([
        kSecAttrKeyType: kSecAttrKeyTypeRSA,
        kSecAttrKeySizeInBits: 3072,
        kSecUseKeychain: keychain,
        kSecPrivateKeyAttrs: [
            kSecAttrIsPermanent: true,
            kSecAttrIsExtractable: false,
            kSecAttrLabel: label,
            kSecAttrApplicationTag: tag,
            kSecAttrAccess: access!,
        ] as CFDictionary,
    ] as CFDictionary, &failure) else {
        throw failure?.takeRetainedValue() as Error? ?? KeyError(operation: "Create login key", status: errSecInternalError)
    }
    return key
}

do {
    try check(SecKeychainSetUserInteractionAllowed(false), "Disable interactive keychain prompts")
    var keychain: SecKeychain?
    try check(SecKeychainOpen(CommandLine.arguments[1], &keychain), "Open login keychain")
    let key = try signingKey(in: keychain!)
    let cert = try certificate(for: key)
    try check(SecItemAdd([
        kSecClass: kSecClassCertificate,
        kSecValueRef: cert,
        kSecUseKeychain: keychain!,
    ] as CFDictionary, nil), "Add project certificate to login keychain")
} catch {
    let description = (error as? KeyError)?.description ?? error.localizedDescription
    FileHandle.standardError.write(Data(("Signing key setup stopped: " + description + "\n").utf8))
    exit(1)
}
