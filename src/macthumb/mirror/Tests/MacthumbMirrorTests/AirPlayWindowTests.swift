import Testing
@testable import MacthumbMirror

@Test func usesOnlyTheWindowTitledExactlyWithThePhoneName() {
    let name = "도현의 iPhone"
    #expect(AirPlayScreen.pick(["도현의 iPhone 2", nil, " 도현의 iPhone "], phoneName: name) == .one(2))
    #expect(AirPlayScreen.pick(["iPhone", "도현의 iPhone 15"], phoneName: name) == .none)
    #expect(AirPlayScreen.pick(["도현의 iPhone", "도현의 iPhone"], phoneName: name) == .many)
}
