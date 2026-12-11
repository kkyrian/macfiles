import Foundation

package enum Entity: String, Encodable {
    case reminders, calendar
}

enum Selection: Equatable {
    case all
    case ids([String])
}

package struct Window: Encodable, Equatable {
    package let from: Date
    package let to: Date

    private static let timestamp = try! NSRegularExpression(
        pattern: #"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]+)?(Z|([+-])([0-9]{2}):([0-9]{2}))\z"#
    )

    init(from: String, to: String) throws {
        guard let start = Self.parse(from), let end = Self.parse(to),
              start < end, end.timeIntervalSince(start) <= 1_460 * 86_400 else {
            throw Failure.window
        }
        self.from = start
        self.to = end
    }

    private static func parse(_ text: String) -> Date? {
        guard let match = timestamp.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) else {
            return nil
        }
        func part(_ index: Int) -> Substring? {
            Range(match.range(at: index), in: text).map { text[$0] }
        }
        func number(_ index: Int) -> Int? { part(index).flatMap { Int($0) } }

        guard let year = number(1), year > 0, let hour = number(4), hour < 24,
              let minute = number(5), minute < 60, let second = number(6), second < 60 else { return nil }
        let components = DateComponents(
            year: year, month: number(2), day: number(3), hour: hour, minute: minute, second: second
        )
        var utc = Calendar(identifier: .iso8601)
        utc.timeZone = TimeZone(secondsFromGMT: 0)!
        // Foundation's ISO parser normalizes impossible dates and offsets.
        guard components.isValidDate(in: utc), let local = utc.date(from: components) else { return nil }

        let offsetHours = number(10) ?? 0
        let offsetMinutes = number(11) ?? 0
        guard offsetHours < 24, offsetMinutes < 60 else { return nil }
        let offset = (offsetHours * 60 + offsetMinutes) * 60 * (part(9) == "-" ? -1 : 1)
        let fraction = part(7).flatMap { Double($0) } ?? 0
        return local.addingTimeInterval(fraction - Double(offset))
    }
}

enum Command: Equatable {
    case version, status, request(Entity)
    case lists, items(Selection)
    case calendars, events(Window, Selection)

    init(_ arguments: [String]) throws {
        switch arguments {
        case ["version"]: self = .version
        case ["status"]: self = .status
        case ["request", "reminders"]: self = .request(.reminders)
        case ["request", "calendar"]: self = .request(.calendar)
        case ["reminders", "lists"]: self = .lists
        case ["calendars"]: self = .calendars
        default:
            if arguments.starts(with: ["reminders", "items"]) {
                let flags = try Flags(arguments.dropFirst(2), idFlag: "--list", window: false)
                self = .items(flags.selection)
            } else if arguments.first == "events" {
                let flags = try Flags(arguments.dropFirst(), idFlag: "--calendar", window: true)
                guard let from = flags.from, let to = flags.to else { throw Failure.usage }
                self = .events(try Window(from: from, to: to), flags.selection)
            } else {
                throw Failure.usage
            }
        }
    }
}

private struct Flags {
    let selection: Selection
    let from: String?
    let to: String?

    init(_ arguments: ArraySlice<String>, idFlag: String, window: Bool) throws {
        var args = arguments.makeIterator()
        var ids: [String] = []
        var seenIDs: Set<String> = []
        var all = false
        var from: String?
        var to: String?
        while let flag = args.next() {
            switch flag {
            case "--all" where !all:
                all = true
            case idFlag:
                guard let id = args.next(), !id.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                      !id.hasPrefix("-"), seenIDs.insert(id).inserted else { throw Failure.usage }
                ids.append(id)
            case "--from" where window && from == nil:
                guard let value = args.next(), !value.hasPrefix("--") else { throw Failure.usage }
                from = value
            case "--to" where window && to == nil:
                guard let value = args.next(), !value.hasPrefix("--") else { throw Failure.usage }
                to = value
            default:
                throw Failure.usage
            }
        }
        guard all == ids.isEmpty else { throw Failure.usage }
        selection = all ? .all : .ids(ids)
        self.from = from
        self.to = to
    }
}
