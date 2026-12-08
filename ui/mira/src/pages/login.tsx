import { useEffect, useState } from "react"
import { Navigate, useSearchParams } from "react-router"

import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { useAuth } from "@/lib/auth"
import { useDocumentTitle } from "@/lib/hooks"

const API_BASE = import.meta.env.VITE_API_URL || ""

type LoginConfig = {
  provider: "password" | "google" | "iap" | "unavailable"
  configured: boolean
}

export function LoginPage() {
  useDocumentTitle("Sign in")
  const { user, loading, login } = useAuth()
  const [search] = useSearchParams()
  const [config, setConfig] = useState<LoginConfig>()
  const [username, setUsername] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    fetch(`${API_BASE}/api/auth/config`, { signal: controller.signal })
      .then((res) => {
        if (!res.ok) throw new Error("Sign-in configuration unavailable")
        return res.json()
      })
      .then(setConfig)
      .catch(() => {
        if (!controller.signal.aborted) {
          setConfig({ provider: "unavailable", configured: false })
        }
      })
    return () => controller.abort()
  }, [])

  if (user) {
    return <Navigate to="/" replace />
  }

  if (loading || !config) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <p className="text-sm text-muted-foreground">Loading...</p>
      </div>
    )
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)
    setSubmitting(true)
    try {
      setError(await login(username, password))
    } catch {
      setError("Sign-in is unavailable. Try again.")
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <Card className="w-full max-w-sm">
        <CardHeader className="text-center">
          <img src="/kory-cream.svg" alt="" className="mx-auto mb-2 hidden h-10 w-10 dark:block" />
          <img src="/kory-green.svg" alt="" className="mx-auto mb-2 h-10 w-10 dark:hidden" />
          <CardTitle className="text-xl">Sign in to Kory Source</CardTitle>
        </CardHeader>
        <CardContent>
          {!config.configured ? (
            <p role="alert" className="text-center text-sm text-destructive">
              Sign-in is unavailable. Contact your administrator.
            </p>
          ) : config.provider === "google" ? (
            <div className="space-y-4">
              {search.get("google") === "failed" && (
                <p role="alert" className="text-sm text-destructive">
                  Google sign-in failed. Check that your account has access and try again.
                </p>
              )}
              <Button asChild className="w-full">
                <a href={`${API_BASE}/api/auth/google/start`}>Sign in with Google</a>
              </Button>
            </div>
          ) : (
            <form onSubmit={handleSubmit} className="space-y-4">
              <Input
                aria-label="Username"
                autoComplete="username"
                placeholder="Username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                autoFocus
              />
              <Input
                aria-label="Password"
                autoComplete="current-password"
                type="password"
                placeholder="Password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
              {error && (
                <p role="alert" className="text-sm text-destructive">{error}</p>
              )}
              <Button
                type="submit"
                className="w-full"
                disabled={submitting || !username || !password}
              >
                {submitting ? "Signing in..." : "Sign in"}
              </Button>
            </form>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
