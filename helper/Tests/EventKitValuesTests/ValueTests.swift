import Foundation
import XCTest
@testable import EventKitValues

final class ValueTests: XCTestCase {
    private let instant = Date(timeIntervalSince1970: 0)
    private let chicago = TimeZone(identifier: "America/Chicago")!

    func testReminderWithDatesAlarmsAndRecurrences() throws {
        let reminder = Reminder(
            id: "r", containerId: "list", title: "提前 **check**", notes: "a\nb", url: "https://example.test/",
            creationDate: instant, lastModifiedDate: instant, timeZone: "Asia/Shanghai", completed: true,
            completionDate: instant, priority: 9,
            dueDateComponents: DateParts(DateComponents(year: 1970, month: 1, day: 1)), dueDate: instant,
            startDateComponents: DateParts(DateComponents(timeZone: chicago, year: 1969, month: 12, day: 31,
                                                         hour: 18, minute: 0, second: 0)), startDate: instant,
            alarms: [
                .absolute(instant),
                .relative(-300.5),
                .location(proximity: "leave", location: AlarmLocation(
                    title: "Park", latitude: 1, longitude: -1, radius: 30
                )),
            ],
            recurrenceRules: [
                RecurrenceRule(frequency: "weekly", interval: 2, firstDayOfWeek: "monday",
                               daysOfWeek: [Weekday(day: "monday", week: 0)], daysOfMonth: [-1],
                               monthsOfYear: [2], weeksOfYear: [3], daysOfYear: [4], setPositions: [1],
                               end: .count(3)),
                RecurrenceRule(frequency: "yearly", interval: 1, firstDayOfWeek: nil, daysOfWeek: nil,
                               daysOfMonth: nil, monthsOfYear: nil, weeksOfYear: nil, daysOfYear: nil,
                               setPositions: nil, end: .date(instant)),
            ]
        )
        let json = #"{"alarms":[{"absoluteDate":"1970-01-01T00:00:00Z"},{"relativeOffset":-300.5},{"location":{"latitude":1,"longitude":-1,"radius":30,"title":"Park"},"proximity":"leave"}],"completed":true,"completionDate":"1970-01-01T00:00:00Z","containerId":"list","creationDate":"1970-01-01T00:00:00Z","dueDate":"1970-01-01T00:00:00Z","dueDateComponents":{"day":1,"month":1,"year":1970},"id":"r","lastModifiedDate":"1970-01-01T00:00:00Z","notes":"a\nb","priority":9,"protocol":1,"recurrenceRules":[{"daysOfMonth":[-1],"daysOfWeek":[{"day":"monday","week":0}],"daysOfYear":[4],"end":{"count":3},"firstDayOfWeek":"monday","frequency":"weekly","interval":2,"monthsOfYear":[2],"setPositions":[1],"weeksOfYear":[3]},{"end":{"date":"1970-01-01T00:00:00Z"},"frequency":"yearly","interval":1}],"startDate":"1970-01-01T00:00:00Z","startDateComponents":{"day":31,"hour":18,"minute":0,"month":12,"second":0,"timeZone":"America/Chicago","year":1969},"timeZone":"Asia/Shanghai","title":"提前 **check**","url":"https://example.test/"}"#
        XCTAssertEqual(String(decoding: try Reply(reminder).stdout, as: UTF8.self), json + "\n")
    }

    func testDetachedEventWithParticipants() throws {
        let event = Event(
            id: "e", containerId: "c", title: "Demo", notes: "note", url: "https://example.test/event",
            location: "Room", structuredLocation: "Building", start: instant, end: instant.addingTimeInterval(86_400),
            occurrenceDate: instant.addingTimeInterval(-86_400), allDay: true,
            firstDay: "1970-01-01", lastDay: "1970-01-01", timeZone: "UTC", detached: true,
            status: "cancelled", availability: "busy",
            organizer: Participant(name: "Organizer", email: "organizer@example.test", url: nil,
                                   status: "accepted", role: "chair", type: "person", isCurrentUser: true),
            attendees: [Participant(name: nil, email: nil, url: "urn:fixture:attendee",
                                    status: "declined", role: "optional", type: "resource", isCurrentUser: false)],
            recurrenceRules: nil, creationDate: instant, lastModifiedDate: instant
        )
        let json = #"{"allDay":true,"attendees":[{"isCurrentUser":false,"role":"optional","status":"declined","type":"resource","url":"urn:fixture:attendee"}],"availability":"busy","containerId":"c","creationDate":"1970-01-01T00:00:00Z","detached":true,"end":"1970-01-02T00:00:00Z","firstDay":"1970-01-01","id":"e","lastDay":"1970-01-01","lastModifiedDate":"1970-01-01T00:00:00Z","location":"Room","notes":"note","occurrenceDate":"1969-12-31T00:00:00Z","organizer":{"email":"organizer@example.test","isCurrentUser":true,"name":"Organizer","role":"chair","status":"accepted","type":"person"},"protocol":1,"start":"1970-01-01T00:00:00Z","status":"cancelled","structuredLocation":"Building","timeZone":"UTC","title":"Demo","url":"https://example.test/event"}"#
        XCTAssertEqual(String(decoding: try Reply(event).stdout, as: UTF8.self), json + "\n")
    }

    func testInclusiveAllDayDatesAcrossFallBack() {
        let formatter = ISO8601DateFormatter()
        let start = formatter.date(from: "2026-10-31T05:00:00Z")!
        let end = formatter.date(from: "2026-11-03T06:00:00Z")!
        let days = AllDayDates(start: start, end: end, timeZone: chicago)
        XCTAssertEqual(days.first, "2026-10-31")
        XCTAssertEqual(days.last, "2026-11-02")
        let zero = AllDayDates(start: start, end: start, timeZone: chicago)
        XCTAssertEqual(zero.first, zero.last)
    }
}
