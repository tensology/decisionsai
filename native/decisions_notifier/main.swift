import AppKit
import Foundation
import UserNotifications

struct NotificationPayload: Decodable {
    let title: String?
    let subtitle: String?
    let body: String?
    let url: String?
    let thread_id: String?
    let group_id: String?
    let sound: Bool?
}

final class NotifierAppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private let center = UNUserNotificationCenter.current()
    private var pendingPayloads: [NotificationPayload] = []
    private var authorized: Bool? = nil
    private var serverSocket: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private let socketPath: String

    init(socketPath: String, initialPayload: NotificationPayload?) {
        self.socketPath = socketPath
        super.init()
        if let initialPayload = initialPayload {
            self.pendingPayloads.append(initialPayload)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        center.delegate = self
        startSocketServer()
        requestAuthorizationAndDrain()
    }

    func applicationWillTerminate(_ notification: Notification) {
        acceptSource?.cancel()
        if serverSocket >= 0 {
            close(serverSocket)
            serverSocket = -1
        }
        unlink(socketPath)
    }

    private func requestAuthorizationAndDrain() {
        center.requestAuthorization(options: [.alert, .sound, .badge]) { [weak self] granted, _ in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.authorized = granted
                let queued = self.pendingPayloads
                self.pendingPayloads.removeAll()
                if granted {
                    for item in queued {
                        self.postNotification(item)
                    }
                }
            }
        }
    }

    func enqueue(_ payload: NotificationPayload) {
        DispatchQueue.main.async {
            if let auth = self.authorized {
                if auth {
                    self.postNotification(payload)
                }
            } else {
                self.pendingPayloads.append(payload)
            }
        }
    }

    private func postNotification(_ payload: NotificationPayload) {
        let content = UNMutableNotificationContent()
        content.title = (payload.title?.isEmpty == false) ? payload.title! : "DecisionsAI"
        if let subtitle = payload.subtitle, !subtitle.isEmpty {
            content.subtitle = subtitle
        }
        content.body = payload.body ?? ""
        if payload.sound == true {
            content.sound = .default
        }
        var userInfo: [AnyHashable: Any] = [:]
        if let url = payload.url, !url.isEmpty {
            userInfo["url"] = url
        }
        if let threadId = payload.thread_id, !threadId.isEmpty {
            content.threadIdentifier = threadId
            userInfo["thread_id"] = threadId
        }
        content.userInfo = userInfo

        let identifier = (payload.group_id?.isEmpty == false)
            ? payload.group_id!
            : "decisions-\(UUID().uuidString)"
        let request = UNNotificationRequest(identifier: identifier, content: content, trigger: nil)
        center.add(request, withCompletionHandler: nil)
    }

    // Show banners even when the helper app is active.
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        if #available(macOS 11.0, *) {
            completionHandler([.banner, .list, .sound])
        } else {
            completionHandler([.alert, .sound])
        }
    }

    // Clicking the notification opens the target thread URL directly (never Script Editor).
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let userInfo = response.notification.request.content.userInfo
        if let urlString = userInfo["url"] as? String,
           let url = URL(string: urlString) {
            NSWorkspace.shared.open(url)
        } else {
            let port = ProcessInfo.processInfo.environment["DECISIONS_WEB_PORT"] ?? "8765"
            if let fallback = URL(string: "http://127.0.0.1:\(port)/development") {
                NSWorkspace.shared.open(fallback)
            }
        }
        completionHandler()
    }

    private func startSocketServer() {
        let dir = (socketPath as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        unlink(socketPath)

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = socketPath.utf8CString
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count <= maxLen else {
            close(fd)
            return
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dest in
                for i in 0..<pathBytes.count {
                    dest[i] = pathBytes[i]
                }
            }
        }

        let bindResult = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindResult == 0, listen(fd, 16) == 0 else {
            close(fd)
            return
        }
        chmod(socketPath, 0o600)
        serverSocket = fd

        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: DispatchQueue.global(qos: .userInitiated))
        source.setEventHandler { [weak self] in
            guard let self = self else { return }
            let client = accept(fd, nil, nil)
            guard client >= 0 else { return }
            defer { close(client) }
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while true {
                let n = read(client, &buffer, buffer.count)
                if n <= 0 { break }
                data.append(buffer, count: n)
                if data.count > 65536 { break }
            }
            if let payload = try? JSONDecoder().decode(NotificationPayload.self, from: data) {
                self.enqueue(payload)
            }
        }
        source.resume()
        acceptSource = source
    }
}

func defaultSocketPath() -> String {
    if let envPath = ProcessInfo.processInfo.environment["DECISIONS_NOTIFIER_SOCK"], !envPath.isEmpty {
        return envPath
    }
    return (NSHomeDirectory() as NSString).appendingPathComponent(".decisions/run/notifier.sock")
}

func parsePayloadFromArgs() -> NotificationPayload? {
    let args = CommandLine.arguments
    if let idx = args.firstIndex(of: "--payload-json"), idx + 1 < args.count {
        if let data = args[idx + 1].data(using: .utf8),
           let decoded = try? JSONDecoder().decode(NotificationPayload.self, from: data) {
            return decoded
        }
    }
    return nil
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = NotifierAppDelegate(socketPath: defaultSocketPath(), initialPayload: parsePayloadFromArgs())
app.delegate = delegate
app.run()
