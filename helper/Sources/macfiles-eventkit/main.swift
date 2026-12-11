import Darwin
import EventKit
import EventKitValues
import Foundation

struct EventKitReader: StoreReader {
    private let store = EKEventStore()

    func containers(for entity: Entity) -> [EKCalendar] { store.calendars(for: entity.native) }
    func containerID(_ container: EKCalendar) -> String { container.calendarIdentifier }
    func reminderContainerID(_ reminder: EKReminder) -> String? { reminder.calendar?.calendarIdentifier }
    func eventContainerID(_ event: EKEvent) -> String? { event.calendar?.calendarIdentifier }

    func reminders(in containers: [EKCalendar]?) -> [EKReminder]? {
        let predicate = store.predicateForReminders(in: containers)
        let completed = DispatchSemaphore(value: 0)
        var result: [EKReminder]?
        _ = store.fetchReminders(matching: predicate) {
            result = $0
            completed.signal()
        }
        completed.wait()
        return result
    }

    func events(in containers: [EKCalendar]?, window: Window) -> [EKEvent]? {
        let predicate = store.predicateForEvents(withStart: window.from, end: window.to, calendars: containers)
        return store.events(matching: predicate)
    }
}

let runner = CommandRunner(status: authorization, request: requestAccess, open: EventKitReader.init)
let reply = await runner.run(Array(CommandLine.arguments.dropFirst()))
FileHandle.standardOutput.write(reply.stdout)
exit(reply.exitCode)
