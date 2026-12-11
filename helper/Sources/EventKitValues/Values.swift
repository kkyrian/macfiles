import Foundation

package struct Source: Encodable {
    package let id: String
    package let title: String
    package let type: String

    package init(
        id: String,
        title: String,
        type: String
    ) {
        self.id = id
        self.title = title
        self.type = type
    }
}

package struct Container: Encodable {
    package let id: String
    package let title: String
    package let type: String
    package let source: Source?

    package init(
        id: String,
        title: String,
        type: String,
        source: Source?
    ) {
        self.id = id
        self.title = title
        self.type = type
        self.source = source
    }
}

package struct AlarmLocation: Encodable {
    package let title: String?
    package let latitude: Double?
    package let longitude: Double?
    package let radius: Double

    package init(
        title: String?,
        latitude: Double?,
        longitude: Double?,
        radius: Double
    ) {
        self.title = title
        self.latitude = latitude
        self.longitude = longitude
        self.radius = radius
    }
}

package struct Weekday: Encodable {
    package let day: String
    package let week: Int

    package init(
        day: String,
        week: Int
    ) {
        self.day = day
        self.week = week
    }
}

package struct RecurrenceRule: Encodable {
    package let frequency: String
    package let interval: Int
    package let firstDayOfWeek: String?
    package let daysOfWeek: [Weekday]?
    package let daysOfMonth: [Int]?
    package let monthsOfYear: [Int]?
    package let weeksOfYear: [Int]?
    package let daysOfYear: [Int]?
    package let setPositions: [Int]?
    package let end: RecurrenceEnd?

    package init(
        frequency: String,
        interval: Int,
        firstDayOfWeek: String?,
        daysOfWeek: [Weekday]?,
        daysOfMonth: [Int]?,
        monthsOfYear: [Int]?,
        weeksOfYear: [Int]?,
        daysOfYear: [Int]?,
        setPositions: [Int]?,
        end: RecurrenceEnd?
    ) {
        self.frequency = frequency
        self.interval = interval
        self.firstDayOfWeek = firstDayOfWeek
        self.daysOfWeek = daysOfWeek
        self.daysOfMonth = daysOfMonth
        self.monthsOfYear = monthsOfYear
        self.weeksOfYear = weeksOfYear
        self.daysOfYear = daysOfYear
        self.setPositions = setPositions
        self.end = end
    }
}

package struct Reminder: Encodable {
    package let id: String
    package let containerId: String
    package let title: String
    package let notes: String?
    package let url: String?
    package let creationDate: Date?
    package let lastModifiedDate: Date?
    package let timeZone: String?
    package let completed: Bool
    package let completionDate: Date?
    package let priority: Int
    package let dueDateComponents: DateParts?
    package let dueDate: Date?
    package let startDateComponents: DateParts?
    package let startDate: Date?
    package let alarms: [Alarm]?
    package let recurrenceRules: [RecurrenceRule]?

    package init(
        id: String,
        containerId: String,
        title: String,
        notes: String?,
        url: String?,
        creationDate: Date?,
        lastModifiedDate: Date?,
        timeZone: String?,
        completed: Bool,
        completionDate: Date?,
        priority: Int,
        dueDateComponents: DateParts?,
        dueDate: Date?,
        startDateComponents: DateParts?,
        startDate: Date?,
        alarms: [Alarm]?,
        recurrenceRules: [RecurrenceRule]?
    ) {
        self.id = id
        self.containerId = containerId
        self.title = title
        self.notes = notes
        self.url = url
        self.creationDate = creationDate
        self.lastModifiedDate = lastModifiedDate
        self.timeZone = timeZone
        self.completed = completed
        self.completionDate = completionDate
        self.priority = priority
        self.dueDateComponents = dueDateComponents
        self.dueDate = dueDate
        self.startDateComponents = startDateComponents
        self.startDate = startDate
        self.alarms = alarms
        self.recurrenceRules = recurrenceRules
    }
}

package struct Participant: Encodable {
    package let name: String?
    package let email: String?
    package let url: String?
    package let status: String
    package let role: String
    package let type: String
    package let isCurrentUser: Bool

    package init(
        name: String?,
        email: String?,
        url: String?,
        status: String,
        role: String,
        type: String,
        isCurrentUser: Bool
    ) {
        self.name = name
        self.email = email
        self.url = url
        self.status = status
        self.role = role
        self.type = type
        self.isCurrentUser = isCurrentUser
    }
}

package struct Event: Encodable {
    package let id: String
    package let containerId: String
    package let title: String
    package let notes: String?
    package let url: String?
    package let location: String?
    package let structuredLocation: String?
    package let start: Date?
    package let end: Date?
    package let occurrenceDate: Date?
    package let allDay: Bool
    package let firstDay: String?
    package let lastDay: String?
    package let timeZone: String?
    package let detached: Bool
    package let status: String
    package let availability: String
    package let organizer: Participant?
    package let attendees: [Participant]?
    package let recurrenceRules: [RecurrenceRule]?
    package let creationDate: Date?
    package let lastModifiedDate: Date?

    package init(
        id: String,
        containerId: String,
        title: String,
        notes: String?,
        url: String?,
        location: String?,
        structuredLocation: String?,
        start: Date?,
        end: Date?,
        occurrenceDate: Date?,
        allDay: Bool,
        firstDay: String?,
        lastDay: String?,
        timeZone: String?,
        detached: Bool,
        status: String,
        availability: String,
        organizer: Participant?,
        attendees: [Participant]?,
        recurrenceRules: [RecurrenceRule]?,
        creationDate: Date?,
        lastModifiedDate: Date?
    ) {
        self.id = id
        self.containerId = containerId
        self.title = title
        self.notes = notes
        self.url = url
        self.location = location
        self.structuredLocation = structuredLocation
        self.start = start
        self.end = end
        self.occurrenceDate = occurrenceDate
        self.allDay = allDay
        self.firstDay = firstDay
        self.lastDay = lastDay
        self.timeZone = timeZone
        self.detached = detached
        self.status = status
        self.availability = availability
        self.organizer = organizer
        self.attendees = attendees
        self.recurrenceRules = recurrenceRules
        self.creationDate = creationDate
        self.lastModifiedDate = lastModifiedDate
    }
}

package struct DateParts: Encodable {
    let year: Int?
    let month: Int?
    let day: Int?
    let hour: Int?
    let minute: Int?
    let second: Int?
    let timeZone: String?

    package init(_ components: DateComponents) {
        year = components.year
        month = components.month
        day = components.day
        hour = components.hour
        minute = components.minute
        second = components.second
        timeZone = components.timeZone?.identifier
    }
}

package enum Alarm: Encodable {
    case absolute(Date)
    case relative(Double)
    case location(proximity: String, location: AlarmLocation)

    private enum CodingKeys: String, CodingKey {
        case absoluteDate, relativeOffset, proximity, location
    }

    package func encode(to encoder: Encoder) throws {
        var output = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .absolute(let date):
            try output.encode(date, forKey: .absoluteDate)
        case .relative(let offset):
            try output.encode(offset, forKey: .relativeOffset)
        case .location(let proximity, let location):
            try output.encode(proximity, forKey: .proximity)
            try output.encode(location, forKey: .location)
        }
    }
}

package enum RecurrenceEnd: Encodable {
    case date(Date)
    case count(Int)

    private enum CodingKeys: String, CodingKey { case date, count }

    package func encode(to encoder: Encoder) throws {
        var output = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .date(let date): try output.encode(date, forKey: .date)
        case .count(let count): try output.encode(count, forKey: .count)
        }
    }
}

package struct AllDayDates {
    package let first: String
    package let last: String

    package init(start: Date, end: Date, timeZone: TimeZone) {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        let lastInstant: Date
        let endDay = calendar.startOfDay(for: end)
        if end > start, end == endDay {
            lastInstant = calendar.date(byAdding: .day, value: -1, to: endDay) ?? end
        } else {
            lastInstant = max(start, end)
        }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = calendar
        formatter.timeZone = timeZone
        formatter.dateFormat = "yyyy-MM-dd"
        first = formatter.string(from: start)
        last = formatter.string(from: lastInstant)
    }
}
