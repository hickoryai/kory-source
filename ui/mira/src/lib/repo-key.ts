export function normalizeRepoOwner(owner: string): string {
  for (const platform of ["gitlab", "forgejo"]) {
    const prefix = `_${platform}/`
    if (owner.startsWith(prefix)) return owner.slice(prefix.length)
  }
  return owner
}

export function splitRepoKey(
  repoKey: string
): [owner: string, repo: string] | null {
  const segments = repoKey.split("/")
  const repo = segments.pop()
  if (!repo || segments.length === 0 || segments.some((segment) => !segment))
    return null
  return [segments.join("/"), repo]
}

export function repositoryHref(key: string, platform?: string): string {
  const match = /^(github|gitlab|forgejo):(.+)$/.exec(key)
  const path = (match?.[2] ?? key).split("/").map(encodeURIComponent).join("/")
  const host = match?.[1] ?? platform
  return `/repos/${path}${host ? `?platform=${encodeURIComponent(host)}` : ""}`
}
