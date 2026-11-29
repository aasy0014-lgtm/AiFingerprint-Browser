import AppKit
import WebKit
import Darwin

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private let fixtureURL: URL
    private let smokeMode: Bool
    private var window: NSWindow?
    private var webView: WKWebView?

    init(fixtureURL: URL, smokeMode: Bool) {
        self.fixtureURL = fixtureURL.standardizedFileURL
        self.smokeMode = smokeMode
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()

        let webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = self
        if #available(macOS 13.3, *) {
            webView.isInspectable = true
        }

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1100, height: 820),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "原生 WKWebView 本机测试"
        window.contentView = webView
        window.center()
        window.makeKeyAndOrderFront(nil)

        self.window = window
        self.webView = webView
        NSApp.activate(ignoringOtherApps: true)

        webView.loadFileURL(
            fixtureURL,
            allowingReadAccessTo: fixtureURL.deletingLastPathComponent()
        )
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url,
              url.isFileURL,
              navigationAction.targetFrame?.isMainFrame == true,
              url.standardizedFileURL == fixtureURL else {
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        print("WKWebView fixture loaded: \(fixtureURL.path)")
        runSmokeCheck(in: webView)
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        fail("WKWebView fixture load failed: \(error.localizedDescription)")
    }

    func webView(
        _ webView: WKWebView,
        didFail navigation: WKNavigation!,
        withError error: Error
    ) {
        fail("WKWebView navigation failed: \(error.localizedDescription)")
    }

    private func runSmokeCheck(in webView: WKWebView) {
        let script = """
        (() => {
          const checks = {};
          const details = {};
          const check = (name, passed, detail) => {
            checks[name] = Boolean(passed);
            if (detail !== undefined) details[name] = detail;
          };
          const root = document.documentElement;
          const panel = document.querySelector(".panel");
          const button = document.getElementById("tap-target");
          const clickCountNode = document.getElementById("click-count");
          const viewportButton = document.getElementById("viewport-fit");
          const viewportMeta = document.querySelector('meta[name="viewport"]');
          const input = document.getElementById("keyboard-input");
          const scrollBox = document.getElementById("scroll-box");
          const safeAreaProbe = document.getElementById("safe-area-probe");

          check("fixtureLoaded", document.readyState === "complete" && Boolean(button));
          check("fixtureStylesLoaded", Boolean(panel) &&
            getComputedStyle(panel).borderTopLeftRadius !== "0px");

          button.click();
          check("buttonHandler", clickCountNode.textContent === "1",
            `activationCount=${clickCountNode.textContent}`);

          viewportButton.click();
          const switchedToAuto = viewportMeta.content.includes("viewport-fit=auto") &&
            viewportButton.getAttribute("aria-pressed") === "false";
          viewportButton.click();
          const switchedBackToCover = viewportMeta.content.includes("viewport-fit=cover") &&
            viewportButton.getAttribute("aria-pressed") === "true";
          check("viewportToggle", switchedToAuto && switchedBackToCover,
            `auto=${switchedToAuto}, cover=${switchedBackToCover}`);

          input.focus();
          const inputFocused = document.activeElement === input;
          input.value = "webkit-smoke";
          input.dispatchEvent(new Event("input", { bubbles: true }));
          check("inputFocusAndValue", inputFocused && input.value === "webkit-smoke");

          const nestedScrollable = scrollBox.scrollHeight > scrollBox.clientHeight;
          scrollBox.scrollTop = Math.min(80, scrollBox.scrollHeight - scrollBox.clientHeight);
          scrollBox.dispatchEvent(new Event("scroll"));
          check("nestedScrollControl", nestedScrollable &&
            document.getElementById("nested-offset").textContent !== "0 px",
            `scrollTop=${scrollBox.scrollTop}`);

          const overflow = root.scrollWidth > root.clientWidth;
          check("noHorizontalOverflow", !overflow,
            `${Math.max(0, root.scrollWidth - root.clientWidth)} px`);

          const safeArea = ["top", "right", "bottom", "left"].map(side =>
            getComputedStyle(safeAreaProbe).getPropertyValue(`padding-${side}`).trim()
          );
          check("safeAreaCssReadable", safeArea.every(value =>
            Number.isFinite(Number.parseFloat(value))
          ), safeArea);

          const pageScrollable = root.scrollHeight > root.clientHeight;
          check("pageScrollable", pageScrollable,
            `document=${root.scrollHeight}px, viewport=${root.clientHeight}px`);

          return {
            environment: "macOS WKWebView + local offline fixture",
            title: document.title,
            viewport: `${window.innerWidth}x${window.innerHeight}`,
            safeArea,
            checks,
            details,
            limitations: [
              "macOS does not verify iPadOS safe-area values or touch delivery",
              "programmatic input checks do not verify the iPad software keyboard"
            ],
            passed: Object.values(checks).every(Boolean)
          };
        })()
        """

        webView.evaluateJavaScript(script) { result, error in
            if let error {
                self.fail("WKWebView smoke check failed: \(error.localizedDescription)")
                return
            }
            guard let report = result as? [String: Any],
                  JSONSerialization.isValidJSONObject(report),
                  let data = try? JSONSerialization.data(
                    withJSONObject: report,
                    options: [.sortedKeys]
                  ),
                  let json = String(data: data, encoding: .utf8) else {
                self.fail("WKWebView smoke check returned an invalid report")
                return
            }
            print("WKWEBKIT_SMOKE \(json)")
            let passed = report["passed"] as? Bool == true
            if self.smokeMode {
                Darwin.exit(passed ? 0 : 1)
            }
        }
    }

    private func fail(_ message: String) {
        fputs("\(message)\n", stderr)
        if smokeMode {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) {
                Darwin.exit(1)
            }
        }
    }
}

@main
@MainActor
enum MacWebKitTest {
    static func main() {
        let arguments = CommandLine.arguments
        let smokeMode = arguments.contains("--smoke")
        let fixtureURL: URL
        if let fixtureArgument = arguments.firstIndex(of: "--fixture"),
           arguments.indices.contains(fixtureArgument + 1) {
            fixtureURL = URL(fileURLWithPath: arguments[fixtureArgument + 1])
        } else if let bundledFixture = Bundle.main.url(
            forResource: "index",
            withExtension: "html",
            subdirectory: "Fixture"
        ) {
            fixtureURL = bundledFixture
        } else {
            fputs(
                "Usage: MacWebKitTest --fixture /absolute/path/to/Fixture/index.html [--smoke]\n",
                stderr
            )
            exit(64)
        }

        guard FileManager.default.fileExists(atPath: fixtureURL.path) else {
            fputs("Fixture not found: \(fixtureURL.path)\n", stderr)
            exit(66)
        }

        let application = NSApplication.shared
        application.setActivationPolicy(.regular)
        let delegate = AppDelegate(fixtureURL: fixtureURL, smokeMode: smokeMode)
        application.delegate = delegate
        application.run()
    }
}
