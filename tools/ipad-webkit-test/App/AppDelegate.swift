import UIKit
import WebKit

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }

        let window = UIWindow(windowScene: windowScene)
        window.rootViewController = FixtureViewController()
        self.window = window
        window.makeKeyAndVisible()
    }
}

final class FixtureViewController: UIViewController, WKNavigationDelegate {
    private let fixtureURL = Bundle.main.url(
        forResource: "index", withExtension: "html", subdirectory: "Fixture"
    )
    private let webView: WKWebView = {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let webView = WKWebView(frame: .zero, configuration: configuration)
        #if DEBUG
        webView.isInspectable = true
        #endif
        return webView
    }()
    private let message = UILabel()
    private let failureView = UIStackView()

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        webView.navigationDelegate = self
        webView.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(webView)

        message.numberOfLines = 0
        message.textAlignment = .center
        message.font = .preferredFont(forTextStyle: .body)
        message.adjustsFontForContentSizeCategory = true

        let retry = UIButton(configuration: .borderedProminent())
        retry.setTitle("重新加载", for: .normal)
        retry.addAction(UIAction { [weak self] _ in self?.loadFixture() }, for: .primaryActionTriggered)

        failureView.axis = .vertical
        failureView.alignment = .center
        failureView.spacing = 16
        failureView.addArrangedSubview(message)
        failureView.addArrangedSubview(retry)
        failureView.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(failureView)

        let safeArea = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: view.topAnchor),
            webView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            webView.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            failureView.centerYAnchor.constraint(equalTo: safeArea.centerYAnchor),
            failureView.leadingAnchor.constraint(equalTo: safeArea.leadingAnchor, constant: 24),
            failureView.trailingAnchor.constraint(equalTo: safeArea.trailingAnchor, constant: -24),
        ])
        loadFixture()
    }

    private func loadFixture() {
        guard let fixtureURL else {
            showFailure("测试页缺失，请重新构建应用。")
            return
        }
        failureView.isHidden = true
        webView.isHidden = false
        webView.loadFileURL(fixtureURL, allowingReadAccessTo: fixtureURL.deletingLastPathComponent())
    }

    private func showFailure(_ explanation: String) {
        message.text = explanation
        webView.isHidden = true
        failureView.isHidden = false
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction) async
        -> WKNavigationActionPolicy
    {
        guard let url = navigationAction.request.url,
              let fixtureURL,
              url.isFileURL,
              navigationAction.targetFrame?.isMainFrame == true,
              url.standardizedFileURL.path == fixtureURL.standardizedFileURL.path else {
            return .cancel
        }
        return .allow
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        showFailure("测试页加载失败。\n\(error.localizedDescription)")
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        showFailure("测试页加载失败。\n\(error.localizedDescription)")
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        showFailure("WebKit 进程已退出，请重新加载。")
    }
}
