// Read Dia document URLs and close only a root-authorized, matching document.
import AppKit
import ApplicationServices
import Foundation
import Darwin

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success ? result : nil
}
func text(_ element: AXUIElement, _ name: String) -> String {
    (attribute(element, name) as? String) ?? ""
}
func address(_ element: AXUIElement, _ name: String = "AXURL") -> String? {
    if let url = attribute(element, name) as? URL { return url.absoluteString }
    if let value = attribute(element, name) as? String, !value.isEmpty { return value }
    return nil
}
func windowID(_ identifier: String) -> String? {
    let prefix = "bigBrowserWindow_"
    guard identifier.hasPrefix(prefix) else { return nil }
    let value = String(identifier.dropFirst(prefix.count))
    return UUID(uuidString: value) == nil ? nil : value
}
func webAddresses(_ window: AXUIElement, deadline: TimeInterval) -> [String]? {
    var queue: [(AXUIElement, Int)] = [(window, 0)]
    var index = 0
    var result: [String] = []
    while index < queue.count {
        guard index < 512, ProcessInfo.processInfo.systemUptime < deadline else { return nil }
        let (element, depth) = queue[index]; index += 1
        let role = text(element, kAXRoleAttribute)
        if role == "AXWebArea" {
            guard let url = address(element), url.utf8.count <= 2048 else { return nil }
            result.append(url)
            continue // Never traverse the document's contents.
        }
        if depth < 14, let children = attribute(element, kAXChildrenAttribute) as? [AXUIElement] {
            queue.append(contentsOf: children.map { ($0, depth + 1) })
        }
    }
    return Array(Set(result)).sorted()
}
func focusedDocument(_ process: AXUIElement) -> String? {
    guard let focus = attribute(process, kAXFocusedUIElementAttribute), CFGetTypeID(focus) == AXUIElementGetTypeID() else { return nil }
    var element = unsafeBitCast(focus, to: AXUIElement.self)
    for _ in 0..<24 {
        if text(element, kAXRoleAttribute) == "AXWebArea" { return address(element) }
        guard let parent = attribute(element, kAXParentAttribute), CFGetTypeID(parent) == AXUIElementGetTypeID() else { return nil }
        element = unsafeBitCast(parent, to: AXUIElement.self)
    }
    return nil
}
func inspectDiaDocuments() -> [String: Any] {
    guard AXIsProcessTrusted() else {
        return ["ok": false, "error": "Включи Focus Dia Guard в Универсальном доступе macOS"]
    }
    var documents: [[String: String]] = []
    let deadline = ProcessInfo.processInfo.systemUptime + 2.0
    for app in NSWorkspace.shared.runningApplications where app.bundleIdentifier == "company.thebrowser.dia" {
        let process = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(process, 0.15)
        guard let windows = attribute(process, kAXWindowsAttribute) as? [AXUIElement] else {
            return ["ok": false, "error": "Не удалось прочитать окна Dia"]
        }
        let focused = focusedDocument(process)
        for window in windows {
            guard let id = windowID(text(window, "AXIdentifier")) else { continue }
            guard documents.count < 8, let urls = webAddresses(window, deadline: deadline) else {
                return ["ok": false, "error": "Проверка адресов Dia не завершена"]
            }
            let url: String
            if urls.count <= 1 { url = urls.first ?? "" }
            else if let focused = focused, urls.contains(focused) { url = focused }
            else if let document = address(window, "AXDocument"), urls.contains(document) { url = document }
            else { return ["ok": false, "error": "Не удалось определить активную панель Dia"] }
            documents.append(["window": id, "url": url])
        }
    }
    let result: [String: Any] = ["ok": true, "documents": documents]
    guard let encoded = try? JSONSerialization.data(withJSONObject: result), encoded.count < 3500 else {
        return ["ok": false, "error": "Слишком много адресов Dia для полной проверки"]
    }
    return result
}
func closeRequestedDocument() -> [String: Any] {
    guard AXIsProcessTrusted() else { return ["ok": false, "error": "Включи Focus Dia Guard в Универсальном доступе macOS"] }
    let path = "/Library/PrivilegedHelperTools/focus-open/dia-document-close-request.json"
    var info = stat()
    guard lstat(path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
          info.st_uid == 0, info.st_mode & 0o022 == 0, info.st_size <= 4096,
          let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
          let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
          let window = request["window"] as? String,
          let expected = request["url"] as? String,
          let nonce = request["nonce"] as? String, UUID(uuidString: nonce) != nil,
          let at = request["issued_at"] as? Double,
          (-1.0...3.0).contains(Date().timeIntervalSince1970 - at) else {
        return ["ok": false, "error": "Нет действующего системного запроса закрытия Dia"]
    }
    for app in NSWorkspace.shared.runningApplications where app.bundleIdentifier == "company.thebrowser.dia" {
        let process = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(process, 0.15)
        guard let focused = attribute(process, kAXFocusedWindowAttribute), CFGetTypeID(focused) == AXUIElementGetTypeID() else { continue }
        let nativeWindow = unsafeBitCast(focused, to: AXUIElement.self)
        guard windowID(text(nativeWindow, "AXIdentifier")) == window else { continue }
        let inspection = inspectDiaDocuments()
        guard inspection["ok"] as? Bool == true,
              let docs = inspection["documents"] as? [[String: String]],
              docs.contains(where: { $0["window"] == window && $0["url"] == expected }) else {
            return ["ok": false, "error": "Страница Dia изменилась перед закрытием"]
        }
        guard let menuBarValue = attribute(process, kAXMenuBarAttribute), CFGetTypeID(menuBarValue) == AXUIElementGetTypeID() else { break }
        let menuBar = unsafeBitCast(menuBarValue, to: AXUIElement.self)
        var queue: [AXUIElement] = [menuBar]
        var index = 0
        while index < queue.count && index < 256 {
            let item = queue[index]; index += 1
            let title = text(item, kAXTitleAttribute).lowercased()
            if text(item, "AXIdentifier") == "closeFocusedContent:" || title == "close tab" || title == "закрыть вкладку" {
                guard AXUIElementPerformAction(item, kAXPressAction as CFString) == .success else { break }
                return ["ok": true, "closed": true, "nonce": nonce]
            }
            if let children = attribute(item, kAXChildrenAttribute) as? [AXUIElement] { queue.append(contentsOf: children) }
        }
    }
    return ["ok": false, "error": "Не удалось закрыть текущую вкладку Dia"]
}

func emit(_ value: [String: Any]) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    print(String(data: data, encoding: .utf8)!)
    exit(0)
}
func selfTest() -> Never {
    precondition(windowID("bigBrowserWindow_E2F7BF3B-8FDD-4F03-8A45-716CE4339842") == "E2F7BF3B-8FDD-4F03-8A45-716CE4339842")
    precondition(windowID("ordinary-window") == nil)
    precondition(windowID("bigBrowserWindow_not-a-uuid") == nil)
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
        guard Darwin.read(fd, &request, 1) == 1, request == 49 || request == 50 else { exit(0) }
        sequence += 1
        var value: [String: Any] = autoreleasepool {
            // Test mode never reads windows and cannot return an inspection
            // response that the privileged observer would accept.
            transportTest ? ["kind": "transport-test", "sequence": sequence, "pid": getpid()] : (request == 50 ? closeRequestedDocument() : inspectDiaDocuments())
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
emit(inspectDiaDocuments())
