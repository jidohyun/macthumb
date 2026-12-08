import CoreBluetooth
import Foundation
import IOBluetooth
import ObjectiveC

// This Mac as the iPhone's Bluetooth keyboard and absolute pointer, for `macthumb mcp --input bt`.
// The way in (HID SDP record, discoverability through CBClassicManager, the macOS 27 Classic channel
// opener) follows iPhoneKit (https://github.com/quangtuyen88/iphone-kit), a repository that publishes
// no license; the descriptor and the record below are written from the specs they cite.
// The order that works on macOS 27: publish the SDP record, stay discoverable until the phone has
// paired from Settings > Bluetooth, page the phone, and only after connectionComplete open L2CAP
// 0x11 (control), then 0x13 (interrupt). The server builds the reports (see macthumb/hid.py).

// HID 1.11 section 6.2.2 short items: a prefix byte (tag, type, data size) and 0, 1, 2 or 4 data bytes.
private struct ReportDescriptor {
    private(set) var bytes: [UInt8] = []

    private mutating func item(tag: UInt8, type: UInt8, _ value: Int, signed: Bool = false) {
        let fits1 = signed ? Int8(exactly: value) != nil : UInt8(exactly: value) != nil
        let fits2 = signed ? Int16(exactly: value) != nil : UInt16(exactly: value) != nil
        let size = fits1 ? 1 : fits2 ? 2 : 4
        bytes.append(tag << 4 | type << 2 | UInt8(size == 4 ? 3 : size))
        bytes += (0..<size).map { UInt8(truncatingIfNeeded: value >> (8 * $0)) }
    }

    // Main items (type 0)
    mutating func input(_ flags: Int) { item(tag: 0x8, type: 0, flags) }
    mutating func output(_ flags: Int) { item(tag: 0x9, type: 0, flags) }
    mutating func begin(_ collection: Int) { item(tag: 0xA, type: 0, collection) }
    mutating func end() { bytes.append(0xC0) }
    // Global items (type 1)
    mutating func usagePage(_ page: Int) { item(tag: 0x0, type: 1, page) }
    mutating func logical(_ range: ClosedRange<Int>) {
        item(tag: 0x1, type: 1, range.lowerBound, signed: true)
        item(tag: 0x2, type: 1, range.upperBound, signed: true)
    }
    mutating func reportID(_ id: Int) { item(tag: 0x8, type: 1, id) }
    mutating func fields(_ count: Int, bits: Int) {
        item(tag: 0x9, type: 1, count)
        item(tag: 0x7, type: 1, bits)
    }
    // Local items (type 2)
    mutating func usage(_ id: Int) { item(tag: 0x0, type: 2, id) }
    mutating func usages(_ range: ClosedRange<Int>) {
        item(tag: 0x1, type: 2, range.lowerBound)
        item(tag: 0x2, type: 2, range.upperBound)
    }
}

// The reports macthumb/hid.py writes: 1 keyboard (modifier bits, a reserved byte, six key usages
// 0..0xFF so the language keys fit), 2 an absolute pointer (three buttons, X and Y 0..32767, wheel),
// 3 one consumer control usage (AC Home). Usage tables: HID Usage Tables 1.5.
private let hidDescriptor: [UInt8] = {
    let application = 0x01, physical = 0x00
    let data = 0x02, constant = 0x01, array = 0x00, relative = 0x06
    let genericDesktop = 0x01, keyboardPage = 0x07, ledPage = 0x08, buttonPage = 0x09, consumerPage = 0x0C
    var d = ReportDescriptor()

    d.usagePage(genericDesktop)
    d.usage(0x06) // Keyboard
    d.begin(application)
    d.reportID(1)
    d.usagePage(keyboardPage)
    d.usages(0xE0...0xE7)
    d.logical(0...1)
    d.fields(8, bits: 1)
    d.input(data)
    d.fields(1, bits: 8)
    d.input(constant)
    d.usagePage(ledPage)
    d.usages(1...5)
    d.fields(5, bits: 1)
    d.output(data)
    d.fields(1, bits: 3)
    d.output(constant)
    d.usagePage(keyboardPage)
    d.usages(0...0xFF)
    d.logical(0...0xFF)
    d.fields(6, bits: 8)
    d.input(array)
    d.end()

    d.usagePage(genericDesktop)
    d.usage(0x02) // Mouse
    d.begin(application)
    d.reportID(2)
    d.usage(0x01) // Pointer
    d.begin(physical)
    d.usagePage(buttonPage)
    d.usages(1...3)
    d.logical(0...1)
    d.fields(3, bits: 1)
    d.input(data)
    d.fields(1, bits: 5)
    d.input(constant)
    d.usagePage(genericDesktop)
    d.usage(0x30) // X
    d.usage(0x31) // Y
    d.logical(0...32767)
    d.fields(2, bits: 16)
    d.input(data)
    d.usage(0x38) // Wheel
    d.logical(-127...127)
    d.fields(1, bits: 8)
    d.input(relative)
    d.end()
    d.end()

    d.usagePage(consumerPage)
    d.usage(0x01) // Consumer Control
    d.begin(application)
    d.reportID(3)
    d.logical(0...0x3FF)
    d.usages(0...0x3FF)
    d.fields(1, bits: 16)
    d.input(array)
    d.end()
    return d.bytes
}()

// The service record a Bluetooth HID device publishes: universal attribute IDs from the Core spec
// (Vol 3, Part B, 5.1) and HID attribute IDs from the HID Profile 1.1.1 SDP attribute table, in the
// dictionary form IOBluetoothSDPServiceRecord takes.
private enum ServiceRecord {
    static func element(_ type: Int, _ size: Int, _ value: Any) -> NSDictionary {
        ["DataElementType": type, "DataElementSize": size, "DataElementValue": value]
    }
    static func uint8(_ value: Int) -> NSDictionary { element(1, 1, value) }
    static func uint16(_ value: Int) -> NSDictionary { element(1, 2, value) }
    static func bool(_ value: Bool) -> NSDictionary { element(5, 1, value) }
    static func uuid(_ value: UInt16) -> IOBluetoothSDPUUID { IOBluetoothSDPUUID(uuid16: value) }

    static var hid: [String: Any] {
        let l2cap = uuid(0x0100), hidp = uuid(0x0011), humanInterfaceDevice = uuid(0x1124)
        let control: BluetoothL2CAPPSM = 0x11, interrupt: BluetoothL2CAPPSM = 0x13
        let attributes: [(id: UInt16, value: Any)] = [
            (0x0001, [humanInterfaceDevice]), // ServiceClassIDList
            (0x0004, [[l2cap, uint16(Int(control))], [hidp]]), // ProtocolDescriptorList
            (0x0005, [uuid(0x1002)]), // BrowseGroupList: public browse root
            (0x0006, [uint16(0x656E), uint16(0x006A), uint16(0x0100)]), // LanguageBaseAttributeIDList: "en", UTF-8
            (0x0009, [[humanInterfaceDevice, uint16(0x0101)]]), // BluetoothProfileDescriptorList: HID 1.1
            (0x000D, [[[l2cap, uint16(Int(interrupt))], [hidp]]]), // AdditionalProtocolDescriptorLists
            (0x0100, "macthumb"), // ServiceName
            (0x0101, "Keyboard and pointer"), // ServiceDescription
            (0x0102, "macthumb"), // ProviderName
            (0x0201, uint16(0x0111)), // HIDParserVersion 1.11
            (0x0202, uint8(0xC0)), // HIDDeviceSubclass: combined keyboard and pointing device
            (0x0203, uint8(0x21)), // HIDCountryCode: US
            (0x0204, bool(true)), // HIDVirtualCable
            (0x0205, bool(true)), // HIDReconnectInitiate
            (0x0206, [[uint8(0x22), element(4, hidDescriptor.count, Data(hidDescriptor))]]), // HIDDescriptorList: report
            (0x0207, [[uint16(0x0409), uint16(0x0100)]]), // HIDLANGIDBaseList: en-US
            (0x0209, bool(true)), // HIDBatteryPower
            (0x020A, bool(true)), // HIDRemoteWake
            (0x020C, uint16(0x0C80)), // HIDSupervisionTimeout: 2 s
            (0x020D, bool(true)), // HIDNormallyConnectable
            (0x020E, bool(false)), // HIDBootDevice
        ]
        return Dictionary(uniqueKeysWithValues: attributes.map { (String(format: "%04X", $0.id), $0.value) })
    }
}

// bluetoothd stays discoverable only while a client holds CBClassicManager's discoverable state;
// IOBluetoothPreferenceSetDiscoverableState does nothing on macOS 27.
private enum Visibility {
    static var manager: NSObject?
    typealias Setter = @convention(c) (AnyObject, Selector, Bool) -> Void
    typealias Getter = @convention(c) (AnyObject, Selector) -> Bool

    static func classicManager() -> NSObject? {
        if let manager { return manager }
        guard let type = NSClassFromString("CBClassicManager") as? NSObject.Type,
              let allocated = type.perform(NSSelectorFromString("alloc"))?.takeUnretainedValue() as? NSObject else { return nil }
        manager = allocated.perform(NSSelectorFromString("initWithQueue:options:"), with: DispatchQueue.main, with: nil)?
            .takeUnretainedValue() as? NSObject
        return manager
    }

    static func set(_ selector: String, _ value: Bool) {
        let sel = NSSelectorFromString(selector)
        guard let m = classicManager(), m.responds(to: sel) else { return }
        unsafeBitCast(m.method(for: sel), to: Setter.self)(m, sel, value)
    }

    static var discoverable: Bool {
        let sel = NSSelectorFromString("discoverable")
        guard let m = classicManager(), m.responds(to: sel) else { return false }
        return unsafeBitCast(m.method(for: sel), to: Getter.self)(m, sel)
    }
}

// macOS 27's aggregate isConnected() can report only a BLE peripheral, so readiness and channel creation
// go through the Classic peer and the private initWithDevice:andClassicPeer:PSM: initializer, used only
// when its type encoding is the one it was written against.
private enum Classic {
    static func peer(_ device: IOBluetoothDevice) -> NSObject? {
        device.responds(to: NSSelectorFromString("peer")) ? device.value(forKey: "peer") as? NSObject : nil
    }

    static func linkUp(_ device: IOBluetoothDevice) -> Bool {
        guard let peer = peer(device), peer.responds(to: NSSelectorFromString("state")) else { return false }
        return (peer.value(forKey: "state") as? NSNumber)?.intValue == 2
    }

    static func open(_ device: IOBluetoothDevice, psm: BluetoothL2CAPPSM, delegate: IOBluetoothL2CAPChannelDelegate) -> IOBluetoothL2CAPChannel? {
        guard let peer = peer(device), linkUp(device) else { return nil }
        let sel = NSSelectorFromString("initWithDevice:andClassicPeer:PSM:")
        guard let method = class_getInstanceMethod(IOBluetoothL2CAPChannel.self, sel),
              let encoding = method_getTypeEncoding(method), String(cString: encoding) == "@36@0:8@16@24S32",
              let allocation = IOBluetoothL2CAPChannel.perform(NSSelectorFromString("alloc")) else {
            NSLog("macthumb: the Classic channel initializer is missing or changed; Bluetooth input is off")
            return nil
        }
        typealias Initializer = @convention(c) (AnyObject, Selector, IOBluetoothDevice, NSObject, BluetoothL2CAPPSM) -> Unmanaged<IOBluetoothL2CAPChannel>?
        let initialize = unsafeBitCast(method_getImplementation(method), to: Initializer.self)
        guard let channel = initialize(allocation.takeUnretainedValue(), sel, device, peer, psm)?.takeRetainedValue() else { return nil }
        channel.setDelegate(delegate)
        return channel
    }

    static func isOpen(_ channel: IOBluetoothL2CAPChannel) -> Bool {
        channel.responds(to: NSSelectorFromString("isOpen")) && (channel.value(forKey: "isOpen") as? NSNumber)?.boolValue == true
    }
}

func normalizedAddress(_ address: String?) -> String {
    (address ?? "").lowercased().replacingOccurrences(of: ":", with: "-")
}

// One phone's HID link. Talks only to `target`; channels from any other device are left alone.
final class BluetoothInput: NSObject, CBCentralManagerDelegate, IOBluetoothL2CAPChannelDelegate {
    enum State: String {
        // off: Bluetooth is off or not allowed. waiting: for the phone to pair or come in range.
        case off, waiting, connecting, ready
    }

    let target: String
    var onChange: ((State) -> Void)?
    private(set) var state = State.waiting {
        didSet { if state != oldValue { onChange?(state) } }
    }
    private(set) var paired = false
    private var central: CBCentralManager?
    private var record: IOBluetoothSDPServiceRecord?
    private var notifications: [IOBluetoothUserNotification] = []
    private var opening: [IOBluetoothL2CAPChannel] = []
    private var control: IOBluetoothL2CAPChannel?
    private var interrupt: IOBluetoothL2CAPChannel?
    private var paging = false
    private var sequence = 0
    private var running = false
    private var attempt = 0
    static let connectLimit: TimeInterval = 15
    private var pointerAt: [UInt8] = [0, 0, 0, 0]

    init(target: String) {
        self.target = normalizedAddress(target)
    }

    func start() {
        central = CBCentralManager(delegate: self, queue: .main)
    }

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        switch central.state {
        case .poweredOn:
            if record == nil { publish() }
            if state == .off { state = .waiting }
            connect()
        case .poweredOff, .unauthorized, .unsupported:
            // bluetoothd drops published records with the radio, so they go now and come back on power-on.
            paging = false
            closeChannels()
            unpublish()
            state = .off
        default:
            break
        }
    }

    private func publish() {
        record = IOBluetoothSDPServiceRecord.publishedServiceRecord(with: ServiceRecord.hid)
        if record == nil { NSLog("macthumb: could not publish the Bluetooth HID record") }
        for psm: BluetoothL2CAPPSM in [0x11, 0x13] {
            if let note = IOBluetoothL2CAPChannel.register(
                forChannelOpenNotifications: self, selector: #selector(incoming(_:channel:)),
                withPSM: psm, direction: kIOBluetoothUserNotificationChannelDirectionIncoming
            ) {
                notifications.append(note)
            }
        }
        if let note = IOBluetoothDevice.register(forConnectNotifications: self, selector: #selector(connected(_:device:))) {
            notifications.append(note)
        }
    }

    // Pages the phone when it has paired with this Mac; until then stays discoverable for it.
    func connect() {
        guard record != nil, state != .ready, state != .connecting, state != .off, !paging,
              let device = IOBluetoothDevice(addressString: target) else { return }
        paired = device.isPaired()
        guard paired else {
            setDiscoverable(true)
            state = .waiting
            return
        }
        paging = true
        state = .connecting
        attempt += 1
        let mine = attempt
        // An L2CAP open the phone refuses can fail without any callback, which would leave the link
        // connecting for good; an attempt that is not ready in time starts over.
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.connectLimit) { [weak self] in
            guard let self, mine == self.attempt, self.state == .connecting else { return }
            self.paging = false
            self.giveUp()
        }
        if device.openConnection(self, withPageTimeout: 0x2000, authenticationRequired: false) != kIOReturnSuccess {
            paging = false
            state = .waiting
        }
    }

    @objc(connectionComplete:status:)
    func connectionComplete(_ device: IOBluetoothDevice?, status: IOReturn) {
        paging = false
        guard status == kIOReturnSuccess, let device else {
            giveUp()
            return
        }
        openWhenLinkUp(device, deadline: Date().addingTimeInterval(1))
    }

    // A failed attempt leaves nothing half open, or the next connect() would wait on it forever.
    private func giveUp() {
        closeChannels()
        state = .waiting
    }

    private func openWhenLinkUp(_ device: IOBluetoothDevice, deadline: Date) {
        guard control == nil else { return }
        if Classic.linkUp(device) {
            open(device, psm: 0x11)
        } else if Date() > deadline {
            giveUp()
        } else {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.025) { [weak self] in self?.openWhenLinkUp(device, deadline: deadline) }
        }
    }

    private func open(_ device: IOBluetoothDevice, psm: BluetoothL2CAPPSM) {
        guard let channel = Classic.open(device, psm: psm, delegate: self) else {
            giveUp()
            return
        }
        opening.append(channel)
        if Classic.isOpen(channel) {
            l2capChannelOpenComplete(channel, status: kIOReturnSuccess)
        }
    }

    @objc private func connected(_ note: IOBluetoothUserNotification, device: IOBluetoothDevice) {
        if normalizedAddress(device.addressString) == target, state != .ready { connect() }
    }

    // The Mac's own keyboard, mouse or trackpad opens these PSMs too; their channels are left alone.
    @objc private func incoming(_ note: IOBluetoothUserNotification, channel: IOBluetoothL2CAPChannel) {
        guard normalizedAddress(channel.device?.addressString) == target else { return }
        channel.setDelegate(self)
        adopt(channel)
    }

    func l2capChannelOpenComplete(_ channel: IOBluetoothL2CAPChannel!, status error: IOReturn) {
        guard let channel, normalizedAddress(channel.device?.addressString) == target else { return }
        guard error == kIOReturnSuccess else {
            // A late failure of a spare open must not take down a link that is already working.
            if state != .ready { giveUp() }
            return
        }
        adopt(channel)
        if channel.psm == 0x11, interrupt == nil, let device = channel.device { open(device, psm: 0x13) }
    }

    private func adopt(_ channel: IOBluetoothL2CAPChannel) {
        if channel.psm == 0x11 { control = channel }
        if channel.psm == 0x13 { interrupt = channel }
        guard control != nil, interrupt != nil, state != .ready else { return }
        // Only references are dropped: IOBluetooth closes by (device, PSM), so closing a spare wrapper
        // would close the live channel too.
        opening.removeAll()
        setDiscoverable(false)
        state = .ready
        _ = write([0xA1, 0x01, 0, 0, 0, 0, 0, 0, 0, 0])
        _ = write([0xA1, 0x03, 0, 0])
    }

    // The phone's requests on the control channel get the minimal answers HID Profile 1.1.1 expects;
    // HID_CONTROL (suspend, exit suspend, virtual cable unplug) takes none.
    func l2capChannelData(_ channel: IOBluetoothL2CAPChannel!, data pointer: UnsafeMutableRawPointer!, length: Int) {
        guard channel === control, length > 0 else { return }
        let bytes = [UInt8](UnsafeRawBufferPointer(start: pointer, count: length))
        var reply: [UInt8]
        switch bytes[0] >> 4 {
        case 0x1: return
        case 0x4:
            let id = bytes.count > 1 ? bytes[1] : 0x01
            reply = [0xA1, id] + [UInt8](repeating: 0, count: [1: 8, 2: 6, 3: 2][id] ?? 8)
        case 0x6: reply = [0xA0, 0x01]
        case 0x8: reply = [0xA0, 0x00]
        case 0x5, 0x7, 0x9: reply = [0x00]
        default: reply = [0x03]
        }
        _ = reply.withUnsafeMutableBytes { channel.writeSync($0.baseAddress, length: UInt16($0.count)) }
    }

    func l2capChannelClosed(_ channel: IOBluetoothL2CAPChannel!) {
        guard channel === control || channel === interrupt else { return }
        closeChannels()
        state = .waiting
    }

    // Writes each report, then waits its milliseconds before the next; `done` gets nil or what went wrong.
    // A newer sequence or cancel() stops this one, and whatever it may have left down is let go.
    func send(_ steps: [(report: [UInt8], wait: Int)], done: @escaping (String?) -> Void) {
        guard state == .ready else {
            done("the iPhone is not connected over Bluetooth")
            return
        }
        if running { releaseAll() }
        sequence += 1
        running = true
        let mine = sequence
        var rest = steps[...]
        func next() {
            guard mine == sequence else { return }
            guard let step = rest.popFirst() else {
                running = false
                return done(nil)
            }
            let status = write(step.report)
            guard status == kIOReturnSuccess else {
                running = false
                releaseAll()
                return done("writing to the iPhone failed with \(status)")
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(step.wait)) { next() }
        }
        next()
    }

    func cancel() {
        sequence += 1
        running = false
        releaseAll()
    }

    // No key, button or consumer control held, with the pointer left where it was.
    private func releaseAll() {
        _ = write([0xA1, 0x01, 0, 0, 0, 0, 0, 0, 0, 0])
        _ = write([0xA1, 0x02, 0] + pointerAt + [0])
        _ = write([0xA1, 0x03, 0, 0])
    }

    private func write(_ report: [UInt8]) -> IOReturn {
        guard let interrupt else { return kIOReturnNotOpen }
        if report.count == 8, report[1] == 0x02 { pointerAt = Array(report[3...6]) }
        let buffer = UnsafeMutableRawPointer.allocate(byteCount: report.count, alignment: 1)
        buffer.copyMemory(from: report, byteCount: report.count)
        let status = interrupt.writeAsync(buffer, length: UInt16(report.count), refcon: buffer)
        if status != kIOReturnSuccess { buffer.deallocate() }
        return status
    }

    func l2capChannelWriteComplete(_ channel: IOBluetoothL2CAPChannel!, refcon: UnsafeMutableRawPointer!, status error: IOReturn) {
        refcon?.deallocate()
    }

    private func setDiscoverable(_ on: Bool) {
        if on { Visibility.set("setBTConnectable:", true) }
        Visibility.set("setBTDiscoverable:", on)
        guard on else { return }
        // The first request right after launch is ignored, so it is made again once.
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            guard let self, !self.paired, self.state != .ready, !Visibility.discoverable else { return }
            Visibility.set("setBTDiscoverable:", true)
        }
    }

    private func closeChannels() {
        let channels = [control, interrupt].compactMap { $0 } + opening
        control = nil
        interrupt = nil
        opening.removeAll()
        channels.forEach { $0.close() }
    }

    private func unpublish() {
        notifications.forEach { $0.unregister() }
        notifications.removeAll()
        _ = record?.remove()
        record = nil
    }

    func stop() {
        cancel()
        closeChannels()
        unpublish()
        setDiscoverable(false)
    }
}
