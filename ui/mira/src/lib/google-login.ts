const API_BASE = import.meta.env.VITE_API_URL || ""
const STATE_KEY = "mira.google-state"
const NONCE_KEY = "mira.google-nonce"

/** A one-time nonce from the server. Google must put it in the ID token's `nonce` claim. */
export async function requestGoogleNonce(): Promise<string> {
  const res = await fetch(`${API_BASE}/api/auth/google/nonce`, {
    method: "POST",
    credentials: "include",
  })
  if (res.status === 429) throw new Error("Too many sign-in attempts. Try again in a few minutes.")
  const data: unknown = res.ok ? await res.json() : null
  const nonce = (data as { nonce?: unknown } | null)?.nonce
  if (typeof nonce !== "string" || !nonce) throw new Error("Google sign-in is unavailable")
  return nonce
}

export async function sharedGoogleLoginUrl(loginUrl: string): Promise<string> {
  const nonce = await requestGoogleNonce()
  const state = window.crypto.randomUUID()
  // sessionStorage keeps the nonce with the tab that started sign-in.
  window.sessionStorage.setItem(STATE_KEY, state)
  window.sessionStorage.setItem(NONCE_KEY, nonce)
  const returnTo = new URL("/login", window.location.origin)
  returnTo.searchParams.set("google_state", state)
  const proxy = new URL(loginUrl)
  proxy.searchParams.set("return_to", returnTo.href)
  proxy.searchParams.set("nonce", nonce)
  return proxy.href
}

export function consumeSharedCredential(): {
  credential: string | null
  nonce: string | null
  invalid: boolean
} {
  const current = new URL(window.location.href)
  const fragment = new URLSearchParams(current.hash.slice(1))
  const credential = fragment.get("credential")
  const state = current.searchParams.get("google_state")
  if (!fragment.has("credential") && !state) {
    return { credential: null, nonce: null, invalid: false }
  }

  fragment.delete("credential")
  current.hash = fragment.toString()
  current.searchParams.delete("google_state")
  window.history.replaceState(window.history.state, "", current.href)

  const expected = window.sessionStorage.getItem(STATE_KEY)
  const nonce = window.sessionStorage.getItem(NONCE_KEY)
  window.sessionStorage.removeItem(STATE_KEY)
  window.sessionStorage.removeItem(NONCE_KEY)
  if (!credential || !state || state !== expected || !nonce) {
    return { credential: null, nonce: null, invalid: true }
  }
  return { credential, nonce, invalid: false }
}

type GoogleIdentity = {
  initialize: (options: {
    client_id: string
    nonce: string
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
