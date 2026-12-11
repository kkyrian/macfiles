import EventKit
import EventKitValues

extension Entity {
    var native: EKEntityType {
        switch self {
        case .reminders: .reminder
        case .calendar: .event
        }
    }
}

func authorization(_ entity: Entity) -> Authorization {
    switch EKEventStore.authorizationStatus(for: entity.native) {
    case .notDetermined: .notDetermined
    case .restricted: .restricted
    case .denied: .denied
    case .fullAccess: .fullAccess
    case .writeOnly: .writeOnly
    @unknown default: .unknown
    }
}

func requestAccess(_ entity: Entity) async {
    let store = EKEventStore()
    switch entity {
    case .reminders: _ = try? await store.requestFullAccessToReminders()
    case .calendar: _ = try? await store.requestFullAccessToEvents()
    }
}
