// Runs one Linux VM with macOS's own virtualization (no Docker, no QEMU). Exits when the guest powers off.
//   runner <serial log> <memory GB> <disk>...   (a disk ending in .iso is read-only)
import Foundation
import Virtualization
setbuf(stdout, nil)
let a = CommandLine.arguments
let c = VZVirtualMachineConfiguration()
c.cpuCount = min(8, ProcessInfo.processInfo.processorCount); c.memorySize = UInt64(a[2])! << 30
let boot = VZEFIBootLoader()
boot.variableStore = try VZEFIVariableStore(creatingVariableStoreAt: URL(fileURLWithPath: a[1] + ".efi"), options: .allowOverwrite)
c.bootLoader = boot; c.platform = VZGenericPlatformConfiguration()
c.storageDevices = try a.dropFirst(3).map {
  VZVirtioBlockDeviceConfiguration(attachment: try VZDiskImageStorageDeviceAttachment(url: URL(fileURLWithPath: $0), readOnly: $0.hasSuffix(".iso")))
}
let n = VZVirtioNetworkDeviceConfiguration(); n.attachment = VZNATNetworkDeviceAttachment(); c.networkDevices = [n]
c.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]
FileManager.default.createFile(atPath: a[1], contents: nil)
let s = VZVirtioConsoleDeviceSerialPortConfiguration()
s.attachment = VZFileHandleSerialPortAttachment(fileHandleForReading: nil, fileHandleForWriting: FileHandle(forWritingAtPath: a[1])!)
c.serialPorts = [s]
try c.validate()
class D: NSObject, VZVirtualMachineDelegate {
  func guestDidStop(_ v: VZVirtualMachine) { exit(0) }
  func virtualMachine(_ v: VZVirtualMachine, didStopWithError e: Error) { print("VM error:", e); exit(1) }
}
let v = VZVirtualMachine(configuration: c); let d = D(); v.delegate = d
v.start { r in if case .failure(let e) = r { print("VM didn't start:", e); exit(1) } }
RunLoop.main.run()
