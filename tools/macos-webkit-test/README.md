# Mac 原生 WKWebView 本机测试

这个轻量 macOS 测试壳加载 iPad 测试工程中的同一份离线 Fixture，不需要 iOS 签名、Apple Developer 账号或 iPad。它使用本机 `WKWebView`，限制导航到该本地 Fixture。冒烟检查输出一行 `WKWEBKIT_SMOKE` JSON，覆盖资源加载、按钮处理器、视口切换、输入控件、嵌套滚动、安全区 CSS 可读性和横向溢出。

```sh
cd tools/macos-webkit-test
swift run MacWebKitTest --fixture ../ipad-webkit-test/App/Fixture/index.html
```

自动检查结束后退出，并通过退出码报告通过或失败：

```sh
swift run MacWebKitTest --fixture ../ipad-webkit-test/App/Fixture/index.html --smoke
```

要打开带窗口的本机测试壳：

```sh
./build-app.sh
APP_PATH="$(ls -td /private/tmp/MacWebKitTest-*.app | head -n 1)"
open "$APP_PATH"
```

本机测试可以验证页面结构、CSS/JavaScript 和基本交互；程序化输入不等同于真实键盘输入。macOS 窗口中的安全区、触摸事件及软键盘行为不能代表 iPadOS。最终 iPad 验收仍需在设备上完成。
