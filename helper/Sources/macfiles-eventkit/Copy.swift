import EventKit
import EventKitValues
import Foundation

extension EventKitReader {
    func copyContainer(_ value: EKCalendar) -> Container {
        Container(
            id: value.calendarIdentifier, title: value.title,
            type: name(value.type.rawValue, ["local", "calDAV", "exchange", "subscription", "birthday"]),
            source: value.source.map {
                Source(id: $0.sourceIdentifier, title: $0.title, type: name($0.sourceType.rawValue, [
                    "local", "exchange", "calDAV", "mobileMe", "subscribed", "birthdays",
                ]))
            }
        )
    }

    func copyReminder(_ value: EKReminder, containerID: String) -> Reminder {
        let due = value.dueDateComponents
        let start = value.startDateComponents
        let calendar = Calendar.current
        return Reminder(
            id: value.calendarItemIdentifier, containerId: containerID, title: value.title ?? "",
            notes: value.notes, url: value.url?.absoluteString,
            creationDate: value.creationDate, lastModifiedDate: value.lastModifiedDate,
            timeZone: value.timeZone?.identifier, completed: value.isCompleted,
            completionDate: value.completionDate, priority: Int(value.priority),
            dueDateComponents: due.map(DateParts.init), dueDate: due.flatMap(calendar.date(from:)),
            startDateComponents: start.map(DateParts.init), startDate: start.flatMap(calendar.date(from:)),
            alarms: value.alarms?.map(alarm), recurrenceRules: value.recurrenceRules?.map(recurrence)
        )
    }

    func copyEvent(_ value: EKEvent, containerID: String) -> Event {
        let start = value.startDate
        let end = value.endDate
        let days: AllDayDates?
        if value.isAllDay, let start, let end {
            days = AllDayDates(start: start, end: end, timeZone: .current)
        } else {
            days = nil
        }
        return Event(
            id: value.calendarItemIdentifier, containerId: containerID, title: value.title ?? "",
            notes: value.notes, url: value.url?.absoluteString,
            location: value.location, structuredLocation: value.structuredLocation?.title,
            start: start, end: end, occurrenceDate: value.occurrenceDate, allDay: value.isAllDay,
            firstDay: days?.first, lastDay: days?.last, timeZone: value.timeZone?.identifier,
            detached: value.isDetached,
            status: name(value.status.rawValue, ["none", "confirmed", "tentative", "cancelled"]),
            availability: value.availability == .notSupported ? "notSupported" : name(
                value.availability.rawValue, ["busy", "free", "tentative", "unavailable"]
            ),
            organizer: value.organizer.map(participant), attendees: value.attendees?.map(participant),
            recurrenceRules: value.recurrenceRules?.map(recurrence),
            creationDate: value.creationDate, lastModifiedDate: value.lastModifiedDate
        )
    }
}

private func name(_ rawValue: Int, _ names: [String]) -> String {
    names.indices.contains(rawValue) ? names[rawValue] : "unknown"
}

private func alarm(_ value: EKAlarm) -> Alarm {
    if let location = value.structuredLocation {
        return .location(
            proximity: name(value.proximity.rawValue, ["none", "enter", "leave"]),
            location: AlarmLocation(
                title: location.title, latitude: location.geoLocation?.coordinate.latitude,
                longitude: location.geoLocation?.coordinate.longitude, radius: location.radius
            )
        )
    }
    if let date = value.absoluteDate { return .absolute(date) }
    return .relative(value.relativeOffset)
}

private func weekday(_ rawValue: Int) -> String {
    name(rawValue - 1, ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"])
}

private func recurrence(_ value: EKRecurrenceRule) -> RecurrenceRule {
    func nonempty<T>(_ array: [T]?) -> [T]? {
        guard let array, !array.isEmpty else { return nil }
        return array
    }
    let end = value.recurrenceEnd.map { end in
        end.endDate.map(RecurrenceEnd.date) ?? .count(end.occurrenceCount)
    }
    return RecurrenceRule(
        frequency: name(value.frequency.rawValue, ["daily", "weekly", "monthly", "yearly"]),
        interval: value.interval,
        firstDayOfWeek: value.firstDayOfTheWeek == 0 ? nil : weekday(value.firstDayOfTheWeek),
        daysOfWeek: nonempty(value.daysOfTheWeek)?.map {
            Weekday(day: weekday($0.dayOfTheWeek.rawValue), week: $0.weekNumber)
        },
        daysOfMonth: nonempty(value.daysOfTheMonth)?.map(\.intValue),
        monthsOfYear: nonempty(value.monthsOfTheYear)?.map(\.intValue),
        weeksOfYear: nonempty(value.weeksOfTheYear)?.map(\.intValue),
        daysOfYear: nonempty(value.daysOfTheYear)?.map(\.intValue),
        setPositions: nonempty(value.setPositions)?.map(\.intValue),
        end: end
    )
}

private func participant(_ value: EKParticipant) -> Participant {
    let url = value.url
    let mailto = url.scheme?.lowercased() == "mailto"
    let email = mailto ? URLComponents(url: url, resolvingAgainstBaseURL: false)?.path : nil
    return Participant(
        name: value.name, email: email, url: mailto ? nil : url.absoluteString,
        status: name(value.participantStatus.rawValue, [
            "unknown", "pending", "accepted", "declined", "tentative", "delegated", "completed", "inProcess",
        ]),
        role: name(value.participantRole.rawValue, ["unknown", "required", "optional", "chair", "nonParticipant"]),
        type: name(value.participantType.rawValue, ["unknown", "person", "room", "resource", "group"]),
        isCurrentUser: value.isCurrentUser
    )
}
