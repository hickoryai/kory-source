const STATE_KEY = "mira.google-state"

export function sharedGoogleLoginUrl(loginUrl: string): string {
  const state = window.crypto.randomUUID()
  window.sessionStorage.setItem(STATE_KEY, state)
  const returnTo = new URL("/login", window.location.origin)
  returnTo.searchParams.set("google_state", state)
  const proxy = new URL(loginUrl)
  proxy.searchParams.set("return_to", returnTo.href)
  return proxy.href
}

export function consumeSharedCredential(): { credential: string | null; invalid: boolean } {
  const current = new URL(window.location.href)
  const fragment = new URLSearchParams(current.hash.slice(1))
  const credential = fragment.get("credential")
  const state = current.searchParams.get("google_state")
  if (!fragment.has("credential") && !state) {
    return { credential: null, invalid: false }
  }

  fragment.delete("credential")
  current.hash = fragment.toString()
  current.searchParams.delete("google_state")
  window.history.replaceState(window.history.state, "", current.href)

  const expected = window.sessionStorage.getItem(STATE_KEY)
  window.sessionStorage.removeItem(STATE_KEY)
  if (!credential || !state || state !== expected) {
    return { credential: null, invalid: true }
  }
  return { credential, invalid: false }
}

type GoogleIdentity = {
  initialize: (options: {
    client_id: string
    callback: (result: { credential: string }) => void
  }) => void
  renderButton: (target: HTMLElement, options: { theme: "outline"; size: "large" }) => void
}

function identity(): GoogleIdentity | undefined {
  return (window as Window & { google?: { accounts: { id: GoogleIdentity } } })
    .google?.accounts.id
}

let script: Promise<GoogleIdentity> | undefined

export function loadGoogleIdentity(): Promise<GoogleIdentity> {
  const loaded = identity()
  if (loaded) return Promise.resolve(loaded)
  script ??= new Promise<GoogleIdentity>((resolve, reject) => {
    const element = document.createElement("script")
    element.src = "https://accounts.google.com/gsi/client"
    element.async = true
    const fail = () => {
      element.remove()
      reject(new Error("Google sign-in is unavailable"))
    }
    element.onerror = fail
    element.onload = () => {
      const google = identity()
      if (google) resolve(google)
      else fail()
    }
    document.head.appendChild(element)
  }).catch((error: unknown) => {
    script = undefined
    throw error
  })
  return script
}
