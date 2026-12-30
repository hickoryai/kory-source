/** Keeps a box on the part of its parent that is on screen, so a tall engine's side list is in view. */
import { useLayoutEffect, type RefObject } from "react"

/** The top and bottom of `el` that the window and every clipping parent leave in view. */
function inView(el: Element): [number, number] {
  let { top, bottom } = el.getBoundingClientRect()
  top = Math.max(top, 0)
  bottom = Math.min(bottom, window.innerHeight)
  for (let at = el.parentElement; at && at !== document.body; at = at.parentElement) {
    const { overflowY } = getComputedStyle(at)
    if (!overflowY || overflowY === "visible") continue
    const clip = at.getBoundingClientRect()
    top = Math.max(top, clip.top)
    bottom = Math.min(bottom, clip.bottom)
  }
  return [top, bottom]
}

export function useVisibleSlice(host: RefObject<HTMLElement | null>, box: HTMLElement | null, open: boolean) {
  // Set on the element itself: it must be in place before the list takes the focus.
  useLayoutEffect(() => {
    const el = host.current
    if (!open || !el || !box) return
    const place = () => {
      const [top, bottom] = inView(el)
      // An engine scrolled out of sight keeps the list over all of itself.
      const seen = bottom > top
      box.style.setProperty("top", seen ? `${top - el.getBoundingClientRect().top}px` : "")
      box.style.setProperty("height", seen ? `${bottom - top}px` : "")
      box.style.setProperty("bottom", seen ? "auto" : "")
    }
    place()
    // Capture, so a scroll of any box around the engine is heard.
    window.addEventListener("scroll", place, true)
    window.addEventListener("resize", place)
    return () => {
      window.removeEventListener("scroll", place, true)
      window.removeEventListener("resize", place)
    }
  }, [host, box, open])
}
