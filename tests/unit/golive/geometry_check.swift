// Runs mac/notch/Geometry.swift with real numbers. Started by test_notch.py where swiftc exists.
import Foundation

func rect(_ x: Double, _ y: Double, _ w: Double, _ h: Double) -> CGRect {
    CGRect(x: x, y: y, width: w, height: h)
}

func expect(_ ok: Bool, _ what: String) {
    if !ok { print("WRONG: \(what)") }
}

@main
struct Check {
    static func main() {
        // 14-inch MacBook Pro: notch 185 x 32, menu bar 37, Dock 70
        let mac = rect(0, 0, 1512, 982)
        let usual = layout(screen: mac, visible: rect(0, 70, 1512, 875), unsafeTop: 32, gap: 185)
        expect(usual.window == rect(476, 0, 560, 982), "window at the notch: \(usual.window)")
        expect(usual.camera == CGSize(width: 185, height: 37), "as high as the menu bar")
        let hiding = layout(screen: mac, visible: mac, unsafeTop: 32, gap: 185)
        expect(hiding.camera == CGSize(width: 185, height: 32), "the menu bar hides itself")

        // the MacBook Pro with Apple's Dynamic Island: hole 59 x 40, menu bar 45
        let hole = layout(screen: mac, visible: rect(0, 0, 1512, 937), unsafeTop: 40, gap: 59)
        expect(hole.camera == .zero && hole.window.maxY == 937, "floats below Apple's island")
        let holeHiding = layout(screen: mac, visible: mac, unsafeTop: 40, gap: 59)
        expect(holeHiding.window.maxY == 942, "below the hole without a menu bar too")

        // a monitor left of the MacBook, lid shut: no camera, menu bar 25
        let wide = rect(-2560, 200, 2560, 1440)
        let monitor = layout(
            screen: wide, visible: rect(-2560, 200, 2560, 1415), unsafeTop: 0, gap: 0)
        expect(monitor.camera == .zero, "no notch on a monitor")
        expect(monitor.window == rect(-1560, 200, 560, 1415), "monitor: \(monitor.window)")

        // the page counts from the top, the screen from the bottom
        let closed = onScreen(rect(163.5, 0, 233, 32), in: usual.window)
        expect(closed == rect(639.5, 950, 233, 32), "closed pill: \(closed)")

        // full screen: the app starts below the camera, the menu bar is gone
        let bar = rect(0, 0, 1512, 37)
        let film = rect(0, 32, 1512, 950)
        func full(_ s: CGRect, _ bars: [CGRect], _ front: [CGRect]) -> Bool {
            isFullScreen(s, primaryTop: 982, menuBars: bars, front: front)
        }
        expect(full(mac, [], [film]), "full screen")
        expect(!full(mac, [bar], [film]), "a menu bar means it is not")
        expect(!full(mac, [], [rect(0, 32, 1200, 950)]), "a narrow window is not")
        expect(!full(mac, [], [rect(0, 32, 1512, 800)]), "a short window is not")
        // `wide` spans 982 - 1640 = -658 to 782 in the window list
        expect(full(wide, [bar], [rect(-2560, -658, 2560, 1440)]), "full screen on the left")
        expect(!full(mac, [], [rect(-2560, -658, 2560, 1440)]), "that is not this screen")
        print("done")
    }
}
