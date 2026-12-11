import Foundation
import XCTest
@testable import EventKitValues

final class CommandTests: XCTestCase {
    private let from = "2026-11-29T06:00:00Z"
    private let to = "2026-11-30T06:00:00Z"

    func testVersionStatusAndExplicitRequests() async {
        let store = FakeStore()
        let runner = store.runner()
        assertReply(await runner.run(["version"]), 0, #"{"helper":"macfiles-eventkit","protocol":1,"version":"1.0.0"}"#)
        XCTAssertEqual(store.log, [])
        store.grants = [.reminders: .notDetermined, .calendar: .writeOnly]
        assertReply(await runner.run(["status"]), 0, #"{"calendar":"writeOnly","protocol":1,"reminders":"notDetermined"}"#)
        assertReply(await runner.run(["request", "calendar"]), 0, #"{"protocol":1,"status":"writeOnly"}"#)
        XCTAssertEqual(store.log, [])
        assertReply(await runner.run(["request", "reminders"]), 0, #"{"protocol":1,"status":"fullAccess"}"#)
        XCTAssertEqual(store.log, ["request:reminders"])
        store.grants[.calendar] = .notDetermined
        store.requestResult = .denied
        assertReply(await runner.run(["request", "calendar"]), 0, #"{"protocol":1,"status":"denied"}"#)
        XCTAssertEqual(store.log, ["request:reminders", "request:calendar"])
        store.grants[.calendar] = .notDetermined
        store.requestResult = .notDetermined
        assertReply(await runner.run(["request", "calendar"]), 3, #"{"entity":"calendar","error":"access","protocol":1,"status":"notDetermined"}"#)
    }

    func testMetadataCommands() async {
        let store = FakeStore()
        let runner = store.runner()
        assertReply(await runner.run(["reminders", "lists"]), 0, #"{"lists":[{"id":"a","source":{"id":"s","title":"Test","type":"calDAV"},"title":"List a","type":"calDAV"},{"id":"b","source":{"id":"s","title":"Test","type":"calDAV"},"title":"List b","type":"calDAV"}],"protocol":1}"#)
        assertReply(await runner.run(["calendars"]), 0, #"{"calendars":[{"id":"c","source":{"id":"s","title":"Test","type":"calDAV"},"title":"List c","type":"calDAV"}],"protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:reminders", "container:a", "container:b",
                                    "open", "inventory:calendar", "container:c"])
    }

    func testRestrictedReadsAndAllScope() async {
        let store = FakeStore()
        let runner = store.runner()
        store.reminderRows = ["b"]
        assertReply(await runner.run(["reminders", "items", "--list", "b", "--list", "a"]), 0, #"{"items":[{"completed":false,"containerId":"b","id":"r","priority":0,"title":"Fixture"}],"lists":[{"id":"b","source":{"id":"s","title":"Test","type":"calDAV"},"title":"List b","type":"calDAV"},{"id":"a","source":{"id":"s","title":"Test","type":"calDAV"},"title":"List a","type":"calDAV"}],"protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:reminders", "items:b,a", "container:b", "container:a", "copy:reminder"])

        store.log = []
        store.eventRows = ["c"]
        assertReply(await runner.run(events(["--calendar", "c"])), 0, #"{"calendars":[{"id":"c","source":{"id":"s","title":"Test","type":"calDAV"},"title":"List c","type":"calDAV"}],"events":[{"allDay":false,"availability":"free","containerId":"c","detached":false,"id":"e","status":"confirmed","title":"Fixture"}],"protocol":1,"window":{"from":"2026-11-29T06:00:00Z","to":"2026-11-30T06:00:00Z"}}"#)
        XCTAssertEqual(store.log, ["open", "inventory:calendar", "events:c", "container:c", "copy:event"])

        store.log = []
        let allRemindersExit = await runner.run(["reminders", "items", "--all"]).exitCode
        XCTAssertEqual(allRemindersExit, 0)
        let allEventsExit = await runner.run(events(["--all"])).exitCode
        XCTAssertEqual(allEventsExit, 0)
        XCTAssertTrue(store.log.contains("items:<nil>"))
        XCTAssertTrue(store.log.contains("events:<nil>"))

        store.log = []
        store.listIDs = []
        store.reminderRows = []
        assertReply(await runner.run(["reminders", "items", "--all"]), 0, #"{"items":[],"lists":[],"protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:reminders", "items:<nil>"])
    }

    func testUsageFailsBeforeOpeningStore() async {
        let store = FakeStore()
        let runner = store.runner()
        let reminder = ["reminders", "items"]
        let cases: [[String]] = [
            [], ["bad"], ["version", "--all"], ["status", "--all"], ["request"], ["request", "events"],
            ["reminders", "lists", "--all"], ["calendars", "extra"],
            reminder, reminder + ["--list"], reminder + ["--list", ""],
            reminder + ["--list", "  "], reminder + ["--list", "--all"],
            reminder + ["--list", "a", "--list", "a"], reminder + ["--all", "--all"],
            reminder + ["--list", "a", "--all"], reminder + ["--calendar", "a"],
            events([]), events(["--calendar", ""]), events(["--calendar", "c", "--all"]),
            events(["--calendar", "c", "--calendar", "c"]), events(["--all", "--all"]),
            events(["--all", "--from", from]), events(["--all", "--to", to]),
            events(["--all", "--list", "a"]), ["events", "--all", "--from", from], ["events", "--to", to, "--all"],
        ]
        for args in cases {
            assertReply(await runner.run(args), 2, #"{"error":"usage","protocol":1}"#)
        }
        XCTAssertEqual(store.log, [])
    }

    func testWindowBoundsBeforeOpeningStore() async {
        let store = FakeStore()
        let runner = store.runner()
        let start = "2020-01-01T00:00:00Z"
        let end = "2023-12-31T00:00:00Z"
        for (start, end) in [
            ("invalid", to), (from, ""), (from, from), (to, from), (from, to + "junk"),
            (start, "2023-12-31T00:00:01Z"), (start, "2023-12-31T00:00:00.0001Z"),
            (from, "2026-11-30"), ("2026-02-30T00:00:00Z", to), (from, "2026-11-29T24:00:00Z"),
            (from, "2026-11-30T00:00:00+24:00"), (from, "2026-11-30T00:00:00+01:99"),
            (from, "2026-11-30T06:00:00"), (from, "2026-13-30T06:00:00Z"),
        ] {
            assertReply(await runner.run(["events", "--all", "--from", start, "--to", end]), 6, #"{"error":"window","protocol":1}"#)
        }
        XCTAssertEqual(store.log, [])
        let limitExit = await runner.run(["events", "--all", "--from", start, "--to", end]).exitCode
        XCTAssertEqual(limitExit, 0)
        let offsetLimitExit = await runner.run(["events", "--all", "--from", "2020-01-01T01:00:00.000+01:00", "--to", end]).exitCode
        XCTAssertEqual(offsetLimitExit, 0)
    }

    func testAccessErrorsNeverOpenOrRequest() async {
        let store = FakeStore()
        let runner = store.runner()
        store.grants = [.reminders: .denied, .calendar: .restricted]
        for args in [["reminders", "lists"], ["reminders", "items", "--all"]] {
            assertReply(await runner.run(args), 3, #"{"entity":"reminders","error":"access","protocol":1,"status":"denied"}"#)
        }
        for args in [["calendars"], events(["--all"])] {
            assertReply(await runner.run(args), 3, #"{"entity":"calendar","error":"access","protocol":1,"status":"restricted"}"#)
        }
        store.grants[.calendar] = .writeOnly
        assertReply(await runner.run(["calendars"]), 3, #"{"entity":"calendar","error":"access","protocol":1,"status":"writeOnly"}"#)
        XCTAssertEqual(store.log, [])
    }

    func testUnknownIDsFailBeforeAnyContentFetch() async {
        let store = FakeStore()
        let runner = store.runner()
        assertReply(await runner.run(["reminders", "items", "--list", "b", "--list", "c"]), 5, #"{"error":"unknownContainer","protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:reminders"])
        store.log = []
        assertReply(await runner.run(events(["--calendar", "c", "--calendar", "a"])), 5, #"{"error":"unknownContainer","protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:calendar"])
    }

    func testStrayRowsFailBeforeAnyFieldsAreCopied() async {
        let store = FakeStore()
        let runner = store.runner()
        store.reminderRows = ["a", "b"]
        assertReply(await runner.run(["reminders", "items", "--list", "a"]), 5, #"{"error":"strayItem","protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:reminders", "items:a"])
        store.log = []
        store.eventRows = ["c", nil]
        assertReply(await runner.run(events(["--all"])), 5, #"{"error":"strayItem","protocol":1}"#)
        XCTAssertEqual(store.log, ["open", "inventory:calendar", "events:<nil>"])
    }

    func testFetchFailureAndDeadline() async {
        let store = FakeStore()
        store.reminderRows = nil
        store.eventRows = nil
        let expected = #"{"error":"eventkit","protocol":1,"stage":"fetch"}"#
        assertReply(await store.runner().run(["reminders", "items", "--all"]), 4, expected)
        assertReply(await store.runner().run(events(["--all"])), 4, expected)

        for args in [["reminders", "items", "--all"], events(["--all"])] {
            let entered = DispatchSemaphore(value: 0)
            let resume = DispatchSemaphore(value: 0)
            let finished = DispatchSemaphore(value: 0)
            store.beforeFetch = {
                entered.signal()
                resume.wait()
                finished.signal()
            }
            assertReply(await store.runner(timeout: .milliseconds(100)).run(args), 4, expected)
            XCTAssertEqual(entered.wait(timeout: .now() + 2), .success)
            resume.signal()
            XCTAssertEqual(finished.wait(timeout: .now() + 2), .success)
        }
    }

    private func events(_ flags: [String]) -> [String] {
        ["events", "--from", from, "--to", to] + flags
    }

    private func assertReply(
        _ reply: Reply, _ code: Int32, _ json: String, file: StaticString = #filePath, line: UInt = #line
    ) {
        XCTAssertEqual(reply.exitCode, code, file: file, line: line)
        XCTAssertEqual(String(decoding: reply.stdout, as: UTF8.self), json + "\n", file: file, line: line)
    }
}

private final class FakeStore: StoreReader {
    var log: [String] = []
    var grants: [Entity: Authorization] = [.reminders: .fullAccess, .calendar: .fullAccess]
    var requestResult: Authorization = .fullAccess
    var listIDs = ["a", "b"]
    var reminderRows: [String?]? = []
    var eventRows: [String?]? = []
    var beforeFetch: () -> Void = {}

    func runner(timeout: DispatchTimeInterval = .seconds(2)) -> CommandRunner<FakeStore> {
        CommandRunner(
            status: { self.grants[$0] ?? .unknown },
            request: { self.log.append("request:\($0.rawValue)"); self.grants[$0] = self.requestResult },
            open: { self.log.append("open"); return self },
            timeout: timeout
        )
    }

    func containers(for entity: Entity) -> [String] {
        log.append("inventory:\(entity.rawValue)")
        return entity == .reminders ? listIDs : ["c"]
    }

    func containerID(_ container: String) -> String { container }
    func reminderContainerID(_ reminder: String?) -> String? { reminder }
    func eventContainerID(_ event: String?) -> String? { event }

    func reminders(in containers: [String]?) -> [String?]? {
        log.append("items:" + (containers?.joined(separator: ",") ?? "<nil>"))
        let result = reminderRows
        beforeFetch()
        return result
    }

    func events(in containers: [String]?, window: Window) -> [String?]? {
        log.append("events:" + (containers?.joined(separator: ",") ?? "<nil>"))
        let result = eventRows
        beforeFetch()
        return result
    }

    func copyContainer(_ container: String) -> Container {
        log.append("container:" + container)
        return Container(id: container, title: "List " + container, type: "calDAV",
                         source: Source(id: "s", title: "Test", type: "calDAV"))
    }

    func copyReminder(_ reminder: String?, containerID: String) -> Reminder {
        log.append("copy:reminder")
        return Reminder(id: "r", containerId: containerID, title: "Fixture", notes: nil, url: nil,
                        creationDate: nil, lastModifiedDate: nil, timeZone: nil, completed: false,
                        completionDate: nil, priority: 0, dueDateComponents: nil, dueDate: nil,
                        startDateComponents: nil, startDate: nil, alarms: nil, recurrenceRules: nil)
    }

    func copyEvent(_ event: String?, containerID: String) -> Event {
        log.append("copy:event")
        return Event(id: "e", containerId: containerID, title: "Fixture", notes: nil, url: nil,
                     location: nil, structuredLocation: nil, start: nil, end: nil, occurrenceDate: nil,
                     allDay: false, firstDay: nil, lastDay: nil, timeZone: nil, detached: false,
                     status: "confirmed", availability: "free", organizer: nil, attendees: nil,
                     recurrenceRules: nil, creationDate: nil, lastModifiedDate: nil)
    }
}
