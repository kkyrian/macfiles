import Foundation

package enum Authorization: String, Encodable {
    case notDetermined, restricted, denied, fullAccess, writeOnly, unknown
}

enum Failure: Error, Encodable {
    case usage
    case access(Entity, Authorization)
    case fetch
    case unknownContainer
    case strayItem
    case window

    var exitCode: Int32 {
        switch self {
        case .usage: 2
        case .access: 3
        case .fetch: 4
        case .unknownContainer, .strayItem: 5
        case .window: 6
        }
    }

    private enum CodingKeys: String, CodingKey { case error, stage, entity, status }

    func encode(to encoder: Encoder) throws {
        var output = encoder.container(keyedBy: CodingKeys.self)
        let name: String
        switch self {
        case .usage: name = "usage"
        case .access(let entity, let status):
            name = "access"
            try output.encode(entity, forKey: .entity)
            try output.encode(status, forKey: .status)
        case .fetch:
            name = "eventkit"
            try output.encode("fetch", forKey: .stage)
        case .unknownContainer: name = "unknownContainer"
        case .strayItem: name = "strayItem"
        case .window: name = "window"
        }
        try output.encode(name, forKey: .error)
    }
}

package struct Reply {
    package let exitCode: Int32
    package let stdout: Data

    init(_ payload: some Encodable, exitCode: Int32 = 0) throws {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .custom { date, encoder in
            var value = encoder.singleValueContainer()
            try value.encode(formatter.string(from: date))
        }
        self.exitCode = exitCode
        self.stdout = try encoder.encode(Envelope(payload: payload)) + Data([10])
    }

    init(_ failure: Failure) {
        // These protocol errors consist entirely of fixed strings and integers.
        try! self.init(failure, exitCode: failure.exitCode)
    }
}

private struct Envelope<Payload: Encodable>: Encodable {
    let payload: Payload

    enum CodingKeys: String, CodingKey { case `protocol` }

    func encode(to encoder: Encoder) throws {
        var output = encoder.container(keyedBy: CodingKeys.self)
        try output.encode(1, forKey: .protocol)
        try payload.encode(to: encoder)
    }
}

package protocol StoreReader {
    associatedtype NativeContainer
    associatedtype NativeReminder
    associatedtype NativeEvent

    func containers(for entity: Entity) -> [NativeContainer]
    func containerID(_ container: NativeContainer) -> String
    func reminderContainerID(_ reminder: NativeReminder) -> String?
    func eventContainerID(_ event: NativeEvent) -> String?
    func reminders(in containers: [NativeContainer]?) -> [NativeReminder]?
    func events(in containers: [NativeContainer]?, window: Window) -> [NativeEvent]?
    func copyContainer(_ container: NativeContainer) -> Container
    func copyReminder(_ reminder: NativeReminder, containerID: String) -> Reminder
    func copyEvent(_ event: NativeEvent, containerID: String) -> Event
}

package struct CommandRunner<Store: StoreReader> {
    let status: (Entity) -> Authorization
    let request: (Entity) async -> Void
    let open: () -> Store
    let timeout: DispatchTimeInterval

    package init(
        status: @escaping (Entity) -> Authorization,
        request: @escaping (Entity) async -> Void,
        open: @escaping () -> Store,
        timeout: DispatchTimeInterval = .seconds(30)
    ) {
        self.status = status
        self.request = request
        self.open = open
        self.timeout = timeout
    }

    package func run(_ arguments: [String]) async -> Reply {
        do {
            switch try Command(arguments) {
            case .version:
                return try Reply(["helper": "macfiles-eventkit", "version": "1.0.0"])
            case .status:
                return try Reply(["reminders": status(.reminders), "calendar": status(.calendar)])
            case .request(let entity):
                let previous = status(entity)
                if previous != .notDetermined {
                    return try Reply(["status": previous])
                }
                await request(entity)
                let current = status(entity)
                if current == .notDetermined { throw Failure.access(entity, current) }
                return try Reply(["status": current])
            case .lists:
                let store = try accessibleStore(for: .reminders)
                return try Reply(["lists": try inventory(store, .reminders).map(store.copyContainer)])
            case .calendars:
                let store = try accessibleStore(for: .calendar)
                return try Reply(["calendars": try inventory(store, .calendar).map(store.copyContainer)])
            case .items(let selection):
                return withDeadline {
                    let store = try accessibleStore(for: .reminders)
                    let selected = try select(selection, from: inventory(store, .reminders), using: store)
                    guard let rows = store.reminders(in: selected.scope) else { throw Failure.fetch }
                    let ids = try validate(rows, in: selected.ids, containerID: store.reminderContainerID)
                    return try Reply(Items(
                        lists: selected.containers.map(store.copyContainer),
                        items: zip(rows, ids).map { store.copyReminder($0.0, containerID: $0.1) }
                    ))
                }
            case .events(let window, let selection):
                return withDeadline {
                    let store = try accessibleStore(for: .calendar)
                    let selected = try select(selection, from: inventory(store, .calendar), using: store)
                    guard let rows = store.events(in: selected.scope, window: window) else { throw Failure.fetch }
                    let ids = try validate(rows, in: selected.ids, containerID: store.eventContainerID)
                    return try Reply(Events(
                        window: window,
                        calendars: selected.containers.map(store.copyContainer),
                        events: zip(rows, ids).map { store.copyEvent($0.0, containerID: $0.1) }
                    ))
                }
            }
        } catch {
            return Reply(error as? Failure ?? .fetch)
        }
    }

    private func accessibleStore(for entity: Entity) throws -> Store {
        let authorization = status(entity)
        guard authorization == .fullAccess else { throw Failure.access(entity, authorization) }
        return open()
    }

    private func inventory(_ store: Store, _ entity: Entity) throws -> [Store.NativeContainer] {
        let containers = store.containers(for: entity)
        guard Set(containers.map(store.containerID)).count == containers.count else {
            throw Failure.unknownContainer
        }
        return containers
    }

    private func select(
        _ selection: Selection, from containers: [Store.NativeContainer], using store: Store
    ) throws -> Resolved<Store.NativeContainer> {
        switch selection {
        case .all:
            return Resolved(containers: containers, scope: nil, ids: Set(containers.map(store.containerID)))
        case .ids(let ids):
            let byID = Dictionary(uniqueKeysWithValues: containers.map { (store.containerID($0), $0) })
            let selected = try ids.map { id in
                guard let container = byID[id] else { throw Failure.unknownContainer }
                return container
            }
            return Resolved(containers: selected, scope: selected, ids: Set(ids))
        }
    }

    private func validate<Row>(
        _ rows: [Row], in ids: Set<String>, containerID: (Row) -> String?
    ) throws -> [String] {
        try rows.map { row in
            guard let id = containerID(row), ids.contains(id) else { throw Failure.strayItem }
            return id
        }
    }

    private func withDeadline(_ read: @escaping () throws -> Reply) -> Reply {
        // Keep each native content read on one worker. On expiry the main thread
        // emits the only reply and exits, even if EventKit is still blocked.
        var result = Reply(.fetch)
        let work = DispatchWorkItem {
            do { result = try read() }
            catch { result = Reply(error as? Failure ?? .fetch) }
        }
        let deadline = DispatchTime.now() + timeout
        DispatchQueue.global(qos: .userInitiated).async(execute: work)
        guard work.wait(timeout: deadline) == .success else { return Reply(.fetch) }
        return result
    }
}

private struct Resolved<Container> {
    let containers: [Container]
    let scope: [Container]?
    let ids: Set<String>
}

private struct Items: Encodable {
    let lists: [Container]
    let items: [Reminder]
}

private struct Events: Encodable {
    let window: Window
    let calendars: [Container]
    let events: [Event]
}
