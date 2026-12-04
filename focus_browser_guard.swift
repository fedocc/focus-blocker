// Inspect native browser chrome only. Never enumerate document contents.
import AppKit
import ApplicationServices
import Foundation
import Darwin

let downloaderID = "com.openmedia.4kvideodownloaderplus"
let blockedLocation = "https://focus-block.invalid/"

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
    return value
}
func text(_ element: AXUIElement, _ name: String) -> String {
    (attribute(element, name) as? String) ?? ""
}
func hostOf(_ raw: String) -> String? {
    let value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    let normalized = value.contains("://") ? value : "https://" + value
    return URLComponents(string: normalized)?.host?.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "."))
}
func isYouTube(_ raw: String) -> Bool {
    guard let host = hostOf(raw) else { return false }
    return ["youtube.com", "youtu.be", "youtube-nocookie.com", "googlevideo.com", "ytimg.com", "youtubei.googleapis.com"].contains {
        host == $0 || host.hasSuffix("." + $0)
    }
}
func browserAddress(_ element: AXUIElement) -> String? {
    for key in ["AXDocument", "AXURL"] {
        if let value = attribute(element, key) as? URL { return value.absoluteString }
        if let value = attribute(element, key) as? String, !value.isEmpty { return value }
    }
    return nil
}
func nativeChildren(_ root: AXUIElement, stopAtWebContent: Bool = true) -> [AXUIElement] {
    var queue: [(AXUIElement, Int)] = [(root, 0)]
    var result: [AXUIElement] = []
    var index = 0
    let deadline = ProcessInfo.processInfo.systemUptime + 0.6
    while index < queue.count && index < 450 && ProcessInfo.processInfo.systemUptime < deadline {
        let (element, depth) = queue[index]; index += 1
        result.append(element)
        let role = text(element, kAXRoleAttribute)
        let identifier = text(element, "AXIdentifier")
        if stopAtWebContent && (role == "AXWebArea" || identifier.contains("QQuickWebEngineView")) { continue }
        if depth < 14, let children = attribute(element, kAXChildrenAttribute) as? [AXUIElement] {
            queue.append(contentsOf: children.map { ($0, depth + 1) })
        }
    }
    return result
}
func windowAddress(_ window: AXUIElement) -> String? {
    if let address = browserAddress(window) { return address }
    for element in nativeChildren(window) where text(element, kAXRoleAttribute) == "AXWebArea" {
        if let address = browserAddress(element) { return address }
    }
    return nil
}
func press(_ element: AXUIElement) -> Bool {
    AXUIElementPerformAction(element, kAXPressAction as CFString) == .success
}
func cancelYouTubeMenu() -> Int {
    guard let app = NSWorkspace.shared.frontmostApplication,
          app.bundleIdentifier == "company.thebrowser.dia" else { return 0 }
    let process = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(process, 0.15)
    guard let focused = attribute(process, kAXFocusedWindowAttribute),
          CFGetTypeID(focused) == AXUIElementGetTypeID() else { return 0 }
    let window = unsafeBitCast(focused, to: AXUIElement.self)
    guard let address = windowAddress(window), isYouTube(address) else { return 0 }
    // Menus are native siblings of the web area. Never walk the page DOM.
    let menus = nativeChildren(process).filter { text($0, kAXRoleAttribute) == "AXMenu" }
    var count = 0
    for menu in menus {
        if AXUIElementPerformAction(menu, kAXCancelAction as CFString) == .success { count += 1 }
    }
    return count
}

struct DownloaderChrome {
    var address: AXUIElement?
    var go: AXUIElement?
    var hide: AXUIElement?
}
func downloaderChrome(_ window: AXUIElement) -> DownloaderChrome {
    var result = DownloaderChrome()
    for element in nativeChildren(window) {
        let role = text(element, kAXRoleAttribute)
        let identifier = text(element, "AXIdentifier")
        if role == "AXTextField" && identifier.hasPrefix("Base::Application.QQuickView.") && identifier.contains("SearchBox") {
            result.address = element
        }
        if role == "AXButton" && identifier.hasSuffix(".hideBrowserButton") { result.hide = element }
        if role == "AXButton" && ["Go", "Перейти"].contains(text(element, kAXTitleAttribute)) { result.go = element }
        if role == "AXButton" && ["Go", "Перейти"].contains(text(element, kAXDescriptionAttribute)) { result.go = element }
    }
    return result
}
func guardDownloader() -> (blocked: Int, terminated: Int) {
    var blocked = 0
    var terminated = 0
    for app in NSRunningApplication.runningApplications(withBundleIdentifier: downloaderID) {
        let process = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(process, 0.15)
        guard let windows = attribute(process, kAXWindowsAttribute) as? [AXUIElement] else { continue }
        for window in windows {
            let chrome = downloaderChrome(window)
            guard let field = chrome.address, let hide = chrome.hide,
                  isYouTube(text(field, kAXValueAttribute)) else { continue }
            // Replace the page before hiding it so buffered video/audio stops.
            // about:blank is interpreted as a YouTube search by this application.
            let set = AXUIElementSetAttributeValue(field, kAXValueAttribute as CFString, blockedLocation as CFString)
            let navigated = set == .success && chrome.go.map { press($0) } == true
            let hidden = navigated && press(hide)
            if hidden { blocked += 1 }
            else if app.forceTerminate() { terminated += 1 }
        }
    }
    return (blocked, terminated)
}
func inspectBrowserWindows() -> [String: Any] {
    guard AXIsProcessTrusted() else {
        return ["ok": false, "error": "Включи Focus Browser Guard в Универсальном доступе macOS"]
    }
    let menus = cancelYouTubeMenu()
    let downloader = guardDownloader()
    return ["ok": true, "menus_closed": menus, "embedded_blocked": downloader.blocked,
            "embedded_terminated": downloader.terminated]
}
func emit(_ value: [String: Any], status: Int32 = 0) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    print(String(data: data, encoding: .utf8)!)
    exit(status)
}
func selfTest() -> Never {
    for value in ["https://www.youtube.com/", "https://m.youtube.com/shorts/abcdefghijk", "https://youtu.be/abcdefghijk", "youtube.com/watch?v=abcdefghijk", "https://youtube.com./", "https://a.googlevideo.com/videoplayback"] {
        precondition(isYouTube(value), "Missed YouTube address")
    }
    for value in ["https://example.com/", "https://youtube.com.example.org/", "https://example.org/youtube.com", "https://youtube.com@ordinary.example/", blockedLocation] {
        precondition(!isYouTube(value), "Blocked an unrelated site")
    }
    emit(["ok": true, "kind": "self-test"])
}

func serveInspections(_ path: String, transportTest: Bool) -> Never {
    let application = NSApplication.shared
    application.setActivationPolicy(.prohibited)
    application.finishLaunching()
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { exit(10) }
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8) + [0]
    guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { exit(11) }
    withUnsafeMutablePointer(to: &address.sun_path) { pointer in
        pointer.withMemoryRebound(to: UInt8.self, capacity: bytes.count) { buffer in
            bytes.withUnsafeBufferPointer { source in
                _ = memcpy(buffer, source.baseAddress!, bytes.count)
            }
        }
    }
    let connected = withUnsafePointer(to: &address) { pointer in
        pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    guard connected == 0 else { exit(12) }
    var uid: uid_t = 0
    var gid: gid_t = 0
    guard getpeereid(fd, &uid, &gid) == 0,
          uid == 0 || (transportTest && uid == geteuid()) else { exit(13) }
    var enabled: Int32 = 1
    _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, socklen_t(MemoryLayout<Int32>.size))
    var sequence = 0
    let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: .main)
    source.setEventHandler {
        var request: UInt8 = 0
        guard Darwin.read(fd, &request, 1) == 1, request == 49 else { exit(0) }
        sequence += 1
        var value: [String: Any] = autoreleasepool {
            // Test mode never reads windows and cannot return an inspection
            // response that the privileged observer would accept.
            transportTest ? ["kind": "transport-test", "sequence": sequence, "pid": getpid()] : inspectBrowserWindows()
        }
        value["schema"] = 2
        if !transportTest { value["kind"] = "inspection" }
        guard var data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]) else { exit(14) }
        data.append(10)
        let complete = data.withUnsafeBytes { buffer -> Bool in
            var offset = 0
            while offset < buffer.count {
                let sent = Darwin.write(fd, buffer.baseAddress!.advanced(by: offset), buffer.count - offset)
                if sent < 0 && errno == EINTR { continue }
                guard sent > 0 else { return false }
                offset += sent
            }
            return true
        }
        if !complete { exit(14) }
    }
    source.resume()
    withExtendedLifetime(source) { application.run() }
    exit(0)
}

if CommandLine.arguments.contains("--self-test") { selfTest() }
if let option = CommandLine.arguments.firstIndex(of: "--serve-socket"), option + 1 < CommandLine.arguments.count {
    serveInspections(CommandLine.arguments[option + 1], transportTest: CommandLine.arguments.contains("--transport-self-test"))
}
if CommandLine.arguments.contains("--request-permission") {
    let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
    emit(["trusted": AXIsProcessTrustedWithOptions(options)])
}
let result = inspectBrowserWindows()
emit(result, status: result["ok"] as? Bool == true ? 0 : 2)
