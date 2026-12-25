// Where things go, as plain sums: no AppKit, so a test can run this file on Linux too.
// Screens are measured from the bottom left, the page and the window list from the top left.

import Foundation

struct Layout: Equatable {
    var window = CGRect.zero
    var camera = CGSize.zero  // what the page leaves empty at the notch; zero: the floating pill
}

/// `gap`: the width between the two halves of the menu bar. `unsafeTop`: how far down the camera
/// reaches. Both are 0 on a screen without a camera.
func layout(screen: CGRect, visible: CGRect, unsafeTop: CGFloat, gap: CGFloat) -> Layout {
    let measured = screen.maxY - visible.maxY
    let bar = (20...64).contains(measured) ? measured : 0  // 0: the menu bar hides itself
    // A notch is far wider than high (185 x 32). The MacBook Pro with Apple's own Dynamic Island
    // has a small hole (59 x 40, measured by the blurt project) that macOS draws over. The pill
    // stays away from that and floats below the menu bar.
    let notch = unsafeTop > 0 && gap >= 3 * unsafeTop
    let top = notch ? screen.maxY : screen.maxY - max(bar, unsafeTop)
    // The page is at most 480 wide, the rest is for its shadow. As high as the screen, because the
    // digest takes 70% of the window. What is empty is transparent and lets clicks through.
    let width: CGFloat = 560
    return Layout(
        window: CGRect(
            x: (screen.midX - width / 2).rounded(), y: screen.minY, width: width,
            height: top - screen.minY),
        camera: notch ? CGSize(width: gap, height: max(unsafeTop, bar)) : .zero)
}

/// The visible shape, from the page's coordinates to the screen's.
func onScreen(_ shape: CGRect, in window: CGRect) -> CGRect {
    CGRect(
        x: window.minX + shape.minX, y: window.maxY - shape.maxY, width: shape.width,
        height: shape.height)
}

/// Does the front app fill this screen, at least up to the camera, with the menu bar gone?
/// `primaryTop`: the top of the screen that the window list is measured from.
func isFullScreen(_ screen: CGRect, primaryTop: CGFloat, menuBars: [CGRect], front: [CGRect]) -> Bool {
    let top = primaryTop - screen.maxY
    func spans(_ w: CGRect) -> Bool {
        w.minX <= screen.minX + 1 && w.maxX >= screen.maxX - 1 && w.maxY > top
            && w.minY < top + screen.height
    }
    return !menuBars.contains(where: spans)
        && front.contains { spans($0) && $0.minY <= top + 64 && $0.maxY >= top + screen.height - 1 }
}
