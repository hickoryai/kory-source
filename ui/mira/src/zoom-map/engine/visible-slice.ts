/** Keeps a box on the part of its parent that is on screen, so a tall or cut off engine's side list is in view. */
import { useLayoutEffect, type RefObject } from "react"

/** The widest the box gets. */
const WIDEST = 400

/** The edges of `el` that the window and every clipping parent leave in view. */
function inView(el: Element) {
  let { left, right, top, bottom } = el.getBoundingClientRect()
  left = Math.max(left, 0)
  // Less any scrollbar of the page itself.
  const page = document.documentElement
  right = Math.min(right, page.clientWidth || window.innerWidth)
  top = Math.max(top, 0)
  bottom = Math.min(bottom, page.clientHeight || window.innerHeight)
  for (let at = el.parentElement; at && at !== document.body; at = at.parentElement) {
    const { overflowX, overflowY } = getComputedStyle(at)
    const across = overflowX && overflowX !== "visible"
    const down = overflowY && overflowY !== "visible"
    if (!across && !down) continue
    // What the parent shows is inside its borders and scrollbars.
    const clip = at.getBoundingClientRect()
    if (across) {
      left = Math.max(left, clip.left + at.clientLeft)
      right = Math.min(right, clip.left + at.clientLeft + at.clientWidth)
    }
    if (down) {
      top = Math.max(top, clip.top + at.clientTop)
      bottom = Math.min(bottom, clip.top + at.clientTop + at.clientHeight)
    }
  }
  return { left, right, top, bottom }
}

export function useVisibleSlice(host: RefObject<HTMLElement | null>, box: HTMLElement | null, open: boolean) {
  // Set on the element itself: it must be in place before the list takes the focus.
  useLayoutEffect(() => {
    const el = host.current
    if (!open || !el || !box) return
    const place = () => {
      const view = inView(el)
      const own = el.getBoundingClientRect()
      // An engine scrolled out of sight keeps the list over all of itself.
      const seen = view.bottom > view.top && view.right > view.left
      box.style.setProperty("top", seen ? `${view.top - own.top}px` : "")
      box.style.setProperty("height", seen ? `${view.bottom - view.top}px` : "")
      box.style.setProperty("bottom", seen ? "auto" : "")
      box.style.setProperty("right", seen ? `${own.right - view.right}px` : "")
      box.style.setProperty("width", seen ? `${Math.min(WIDEST, view.right - view.left)}px` : "")
    }
    place()
    // Capture, so a scroll of any box around the engine is heard.
    window.addEventListener("scroll", place, true)
    window.addEventListener("resize", place)
    // A split pane can change the room without the window changing.
    const sized = typeof ResizeObserver === "function" ? new ResizeObserver(place) : null
    for (let at: Element | null = el; at; at = at.parentElement) sized?.observe(at)
    return () => {
      window.removeEventListener("scroll", place, true)
      window.removeEventListener("resize", place)
      sized?.disconnect()
    }
  }, [host, box, open])
}
