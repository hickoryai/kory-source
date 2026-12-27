import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import {
  BrowserRouter,
  MemoryRouter,
  NavLink,
  Route,
  Routes,
  useLocation,
} from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import {
  agentsApi,
  apiErrorDetail,
  type AgentDetail,
  type AgentDirectory,
  type AgentSession,
  type StartRequest,
  type Workstation,
  type WorkstationPool,
} from "@/lib/api/agents"

import { AgentsPage, PendingStartsProvider } from "./agents"
import {
  buildGroups,
  parseReserve,
  prReference,
  readingTime,
  startBlockedReason,
  ticketRepositories,
} from "./agents-model"

const ME = "me@example.com"
const OTHER = "other@example.com"
const NOW = 1_800_000_000

function session(fields: Partial<AgentSession>): AgentSession {
  return {
    id: "s-1",
    owner: ME,
    owner_known: true,
    agent: "agent-1",
    actor_kind: "agent",
    model: "example-model-1",
    client: "",
    workstation: "",
    workstation_id: "",
    launch_request: "",
    repo: "example/service",
    task: "",
    ticket: "",
    pr: "",
    parent_session: "",
    status: "live",
    epoch: 1,
    registered_at: NOW,
    renewed_at: NOW,
    expires_at: NOW + 90,
    messaging: "available",
    messaging_reason: "",
    can_message: true,
    ...fields,
  }
}

function workstation(fields: Partial<Workstation>): Workstation {
  return {
    id: "w-mine",
    name: "devbox",
    owner: ME,
    client: "",
    status: "online",
    connected: true,
    last_seen_at: NOW - 5,
    registered_at: NOW - 1000,
    can_start: true,
    start_blocked: "",
    repositories: [
      {
        key: "example/service",
        label: "example/service",
        available: true,
        reason: "",
      },
    ],
    capacity: { free: 1, total: 2 },
    can_manage: true,
    dedicated: false,
    ...fields,
  }
}

function directory(fields: Partial<AgentDirectory>): AgentDirectory {
  return {
    items: [],
    organization_allows_all: false,
    me: ME,
    modes: ["queue", "interrupt"],
    is_admin: false,
    workstations: [],
    now: NOW,
    ...fields,
  }
}

function start(fields: Partial<StartRequest>): StartRequest {
  return {
    id: "r-1",
    request_id: "ui-1",
    workstation_id: "w-mine",
    repository: "example/service",
    requested_by: ME,
    status: "pending",
    code: "",
    reason: "",
    session_id: "",
    created_at: NOW,
    claimed_at: 0,
    finished_at: 0,
    expires_at: NOW + 60,
    ...fields,
  }
}

const MINE = workstation({})
const THEIRS = workstation({
  id: "w-theirs",
  name: "devbox",
  owner: OTHER,
  can_start: false,
  start_blocked: "not_owner",
  repositories: [],
  capacity: null,
})
const EMPTY_INACTIVE = workstation({
  id: "w-idle",
  name: "sleeper",
  status: "inactive",
  connected: false,
  last_seen_at: NOW - 600,
  can_start: false,
  start_blocked: "offline",
})

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>
}

function page(path = "/agents") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <PendingStartsProvider>
        <Routes>
          <Route path="agents/:sessionId?" element={<AgentsPage />} />
        </Routes>
      </PendingStartsProvider>
      <Where />
    </MemoryRouter>
  )
}

const PREFS = "kory-source.agents.v1"

function showAllStatuses() {
  window.localStorage.setItem(PREFS, JSON.stringify({ status: "__all__" }))
}

function group(name: RegExp | string) {
  return screen.getByRole("region", { name })
}

function bar(region: HTMLElement) {
  return within(region).getAllByRole("button")[0]
}

beforeEach(() => {
  window.localStorage.clear()
})

afterEach(() => {
  cleanup()
  window.history.replaceState(null, "", "/")
  vi.restoreAllMocks()
})

describe("grouping", () => {
  it("never merges a session into a registered workstation by name alone", () => {
    const groups = buildGroups(
      [MINE, THEIRS],
      [
        session({
          id: "verified",
          workstation: "devbox",
          workstation_id: "w-mine",
        }),
        session({ id: "legacy", workstation: "devbox" }),
        session({ id: "nameless" }),
      ]
    )
    expect(groups.map((g) => [g.key, g.sessions.map((s) => s.id)])).toEqual([
      ["ws:w-mine", ["verified"]],
      ["ws:w-theirs", []],
      ["box:devbox", ["legacy"]],
      ["unknown-box", ["nameless"]],
    ])
    expect(startBlockedReason(groups[0])).toBe("")
    expect(startBlockedReason(groups[1])).toContain(
      `Only ${OTHER} and Source admins`
    )
    expect(startBlockedReason(groups[2])).toContain("cannot verify")
  })

  it("lists a machine once when Source links its sessions to its workstation", () => {
    const entries = (workstation_id: string) =>
      buildGroups(
        [MINE],
        ["one", "two"].map((id) =>
          session({ id, workstation: "devbox", workstation_id })
        )
      ).map((g) => [g.key, g.sessions.map((s) => s.id)])
    expect(entries("w-mine")).toEqual([["ws:w-mine", ["one", "two"]]])
    // Without the link the same machine is a registered entry and a reported one.
    expect(entries("")).toEqual([
      ["ws:w-mine", []],
      ["box:devbox", ["one", "two"]],
    ])
  })

  it("reads the code and message of a refused request", () => {
    const refused = new Error(
      'API error 409: {"detail":{"code":"capacity_exhausted","message":"no slot"}}'
    )
    expect(apiErrorDetail(refused)).toEqual({
      status: 409,
      code: "capacity_exhausted",
      message: "no slot",
    })
    expect(apiErrorDetail(new Error("Failed to fetch")).status).toBe(0)
  })
})

describe("AgentsPage", () => {
  it("lists every workstation, opens only the viewer's own, and keeps their choices", async () => {
    showAllStatuses()
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE, THEIRS, EMPTY_INACTIVE],
        items: [
          session({
            id: "mine-1",
            task: "Fix importer",
            workstation_id: "w-mine",
          }),
          session({
            id: "theirs-1",
            task: "Review",
            owner: OTHER,
            workstation_id: "w-theirs",
          }),
          session({
            id: "old-1",
            task: "Legacy",
            owner: OTHER,
            workstation: "laptop",
          }),
          session({ id: "lost-1", task: "Nameless", owner: OTHER }),
        ],
      })
    )
    const first = page()
    await screen.findByText("Fix importer")
    const regions = screen.getAllByRole("region")
    expect(regions.map((r) => r.getAttribute("data-group"))).toEqual([
      "ws:w-mine",
      "ws:w-theirs",
      "ws:w-idle",
      "box:laptop",
      "unknown-box",
    ])
    // Mine are open (including my box with no agents); other people's are closed.
    expect(regions.map((r) => bar(r).getAttribute("aria-expanded"))).toEqual([
      "true",
      "false",
      "true",
      "false",
      "false",
    ])
    const idle = group("Workstation sleeper")
    expect(idle.textContent).toContain("Inactive")
    expect(idle.textContent).toContain("Last contact 10 min ago")
    expect(idle.textContent).toContain("0 agents")
    expect(idle.textContent).toContain(
      "No agents. This workstation is not checking in."
    )
    expect(regions[0].textContent).toContain("Online")
    expect(regions[0].textContent).toContain("1 agent")
    expect(group("Workstation laptop").textContent).toContain("Unverified")
    expect(group("Workstation Unknown workstation").textContent).toContain(
      "1 agent"
    )
    expect(screen.queryByText("Review")).toBeNull()

    // The viewer's choices survive a refresh of the page.
    fireEvent.click(bar(regions[1]))
    expect(screen.getByText("Review")).toBeTruthy()
    fireEvent.click(bar(regions[0]))
    expect(screen.queryByText("Fix importer")).toBeNull()
    first.unmount()
    page()
    await screen.findByText("Review")
    expect(
      screen
        .getAllByRole("region")
        .map((r) => bar(r).getAttribute("aria-expanded"))
    ).toEqual(["false", "true", "true", "false", "false"])
  })

  it("shows an online workstation with no agents as Idle", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    expect(region.textContent).toContain("Idle")
    expect(region.textContent).toContain(
      "No agents are running on this workstation."
    )
  })

  it("explains why + is off for other viewers, offline boxes and unverified groups", async () => {
    showAllStatuses()
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE, THEIRS, EMPTY_INACTIVE],
        items: [session({ id: "old-1", workstation: "laptop" })],
      })
    )
    page()
    await screen.findByRole("region", { name: "Workstation sleeper" })
    const plus = (region: HTMLElement) =>
      within(region).getByRole("button", { name: /^Start a session on/ })
    const [mine, theirs, sleeper, laptop] = screen.getAllByRole("region")
    expect(plus(mine).getAttribute("aria-disabled")).toBeNull()
    for (const [region, words] of [
      [theirs, `Only ${OTHER} and Source admins can start sessions`],
      [sleeper, "is not connected"],
      [laptop, "cannot verify the workstation"],
    ] as const) {
      const button = plus(region)
      expect(button.getAttribute("aria-disabled")).toBe("true")
      const reason = document.getElementById(
        button.getAttribute("aria-describedby")!
      )!
      expect(reason.textContent).toContain(words)
      fireEvent.click(button)
    }
    expect(screen.queryByRole("dialog")).toBeNull()
  })

  it("starts a session once, then reveals and marks the new agent past a filter", async () => {
    window.localStorage.setItem(
      "kory-source.agents.v1",
      JSON.stringify({
        open: { "ws:w-mine": false },
        owner: `owner:${OTHER}`,
        box: "__all__",
      })
    )
    const list = vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE],
        items: [
          session({
            id: "theirs-1",
            task: "Review",
            owner: OTHER,
            workstation: "laptop",
          }),
        ],
      })
    )
    const post = vi
      .spyOn(agentsApi, "startSession")
      .mockResolvedValue(start({ status: "pending" }))
    const poll = vi
      .spyOn(agentsApi, "getStart")
      .mockResolvedValue(start({ status: "claimed", claimed_at: NOW }))
    page()
    // The owner filter hides my own empty workstation; clear it to reach +.
    await screen.findByRole("region", { name: "Workstation laptop" })
    expect(
      screen.queryByRole("region", { name: "Workstation devbox" })
    ).toBeNull()
    window.localStorage.setItem(
      "kory-source.agents.v1",
      JSON.stringify({
        open: { "ws:w-mine": false },
        owner: `owner:${ME}`,
        box: "__all__",
      })
    )
    cleanup()
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    expect(bar(region).getAttribute("aria-expanded")).toBe("false")
    const plus = within(region).getByRole("button", {
      name: "Start a session on devbox",
    })
    plus.focus()
    fireEvent.click(plus)

    const dialog = await screen.findByRole("dialog", {
      name: "Start a session",
    })
    expect(dialog.textContent).toContain("On devbox")
    expect(dialog.textContent).toContain(ME)
    const send = within(dialog).getByRole("button", { name: "Send" })
    // A message is required.
    expect(send.hasAttribute("disabled")).toBe(true)
    fireEvent.change(within(dialog).getByLabelText("First message"), {
      target: { value: "Fix the importer" },
    })
    fireEvent.click(send)
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    const sent = post.mock.calls[0]
    expect(sent[0]).toBe("w-mine")
    expect(sent[1]).toMatchObject({
      repository: "example/service",
      message: "Fix the importer",
    })
    expect(sent[1].request_id).toMatch(/^ui-/)
    await within(dialog).findByText(/Starting\. The workstation is launching/)
    // While it is in flight, Send is off: a second click cannot start another.
    expect(
      within(dialog)
        .getByRole("button", { name: "Starting…" })
        .hasAttribute("disabled")
    ).toBe(true)
    await waitFor(() => expect(poll).toHaveBeenCalledWith("r-1"), {
      timeout: 3000,
    })

    // Confirmation: the session is under my workstation, owned by someone the filter hides.
    list.mockResolvedValue(
      directory({
        workstations: [MINE],
        items: [
          session({
            id: "theirs-1",
            task: "Review",
            owner: OTHER,
            workstation: "laptop",
          }),
          session({
            id: "s-new",
            task: "New work",
            owner: OTHER,
            workstation_id: "w-mine",
          }),
        ],
      })
    )
    poll.mockResolvedValue(start({ status: "started", session_id: "s-new" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), {
      timeout: 3000,
    })
    const row = await screen.findByText("New work")
    const button = row.closest("button")!
    expect(button.getAttribute("data-highlight")).toBe("true")
    expect(button.textContent).toContain("New session")
    const after = screen.getByRole("region", { name: "Workstation devbox" })
    expect(bar(after).getAttribute("aria-expanded")).toBe("true")
    expect(post).toHaveBeenCalledTimes(1)
    // Focus went back to the + that opened the dialog.
    await waitFor(() =>
      expect(document.activeElement?.getAttribute("aria-label")).toBe(
        "Start a session on devbox"
      )
    )
    fireEvent.click(bar(after))
    expect(bar(after).getAttribute("aria-expanded")).toBe("false")
    expect(screen.queryByText("New work")).toBeNull()
    cleanup()
    page()
    const restored = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    expect(bar(restored).getAttribute("aria-expanded")).toBe("false")
    // The draft is gone: the next start begins empty.
    fireEvent.click(
      within(restored).getByRole("button", {
        name: "Start a session on devbox",
      })
    )
    const again = await screen.findByRole("dialog", { name: "Start a session" })
    expect(
      (within(again).getByLabelText("First message") as HTMLTextAreaElement)
        .value
    ).toBe("")
  })

  it.each([false, true])(
    "keeps checking after a 404 and highlights the late launch without another Send (reload=%s)",
    async (reload) => {
      const list = vi
        .spyOn(agentsApi, "listAgents")
        .mockResolvedValue(directory({ workstations: [MINE] }))
      const post = vi
        .spyOn(agentsApi, "startSession")
        .mockRejectedValue(new Error("reply lost"))
      const poll = vi
        .spyOn(agentsApi, "getStart")
        .mockRejectedValueOnce(new Error("API error 404: missing"))
        .mockResolvedValue(start({ status: "claimed", claimed_at: NOW }))
      page()
      fireEvent.click(
        await screen.findByRole("button", { name: "Start a session on devbox" })
      )
      fireEvent.change(await screen.findByLabelText("First message"), {
        target: { value: "Delayed work" },
      })
      fireEvent.click(screen.getByRole("button", { name: "Send" }))
      if (reload) {
        await screen.findByRole("alert")
        cleanup()
        poll.mockClear()
        poll.mockRejectedValueOnce(new Error("API error 404: missing"))
        page()
        fireEvent.click(
          await screen.findByRole("button", {
            name: "Start a session on devbox",
          })
        )
        const field = (await screen.findByLabelText(
          "First message"
        )) as HTMLTextAreaElement
        expect(field.value).toBe("")
        expect(field.disabled).toBe(true)
        expect(
          await screen.findByRole("button", { name: "Dismiss this request" })
        ).toBeTruthy()
        expect(
          screen
            .getByRole("button", { name: "Starting…" })
            .hasAttribute("disabled")
        ).toBe(true)
      }
      expect((await screen.findByRole("alert")).textContent).toContain(
        "no record"
      )
      const key = "client:" + post.mock.calls[0][1].request_id
      await screen.findByText(
        /Starting. The workstation is launching/,
        {},
        { timeout: 3000 }
      )
      expect(poll.mock.calls.slice(0, 2)).toEqual([[key], [key]])
      expect(screen.queryByRole("alert")).toBeNull()
      expect(
        screen
          .getByRole("button", { name: "Starting…" })
          .hasAttribute("disabled")
      ).toBe(true)
      list.mockResolvedValue(
        directory({
          workstations: [MINE],
          items: [
            session({
              id: "s-late",
              workstation_id: MINE.id,
              task: "Delayed work",
            }),
          ],
        })
      )
      poll.mockResolvedValue(start({ status: "started", session_id: "s-late" }))
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), {
        timeout: 3000,
      })
      const rows = await screen.findAllByText("Delayed work")
      expect(rows).toHaveLength(1)
      expect(rows[0].closest("button")?.getAttribute("data-highlight")).toBe(
        "true"
      )
      expect(post).toHaveBeenCalledTimes(1)
    }
  )

  it.each(["expired", "claimed", "lost reply"])(
    "only unlocks a missing restored start after Source expires its key (%s)",
    async (result) => {
      window.localStorage.setItem(
        "kory-source.agents.v1",
        JSON.stringify({ starts: { [MINE.id]: "client:ui-1" } })
      )
      vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
        directory({ workstations: [MINE] })
      )
      const post = vi.spyOn(agentsApi, "startSession")
      const poll = vi
        .spyOn(agentsApi, "getStart")
        .mockRejectedValue(new Error("API error 404: missing"))
      const dismiss = vi.spyOn(agentsApi, "dismissMissingStart")
      const expired = start({ status: "expired", code: "dismissed" })
      if (result === "lost reply")
        dismiss.mockRejectedValue(new Error("offline"))
      else
        dismiss.mockResolvedValue(
          result === "expired"
            ? expired
            : start({ status: "claimed", claimed_at: NOW })
        )
      page()
      fireEvent.click(
        await screen.findByRole("button", { name: "Start a session on devbox" })
      )
      await screen.findByText(/Source has no record/)
      const box = screen.getByLabelText("First message") as HTMLTextAreaElement
      expect(box.disabled).toBe(true)
      fireEvent.click(
        screen.getByRole("button", { name: "Dismiss this request" })
      )
      expect(dismiss).toHaveBeenCalledWith(MINE.id, "ui-1")
      if (result === "claimed") {
        await screen.findByText(/Starting. The workstation is launching/)
        expect(box.disabled).toBe(true)
        expect(
          screen.queryByRole("button", { name: "Dismiss this request" })
        ).toBeNull()
      } else {
        if (result === "lost reply") {
          await screen.findByText(/Could not check this start/)
          expect(box.disabled).toBe(true)
          poll.mockResolvedValue(expired)
        }
        await waitFor(() => expect(box.disabled).toBe(false), { timeout: 3000 })
        expect(box.value).toBe("")
      }
      expect(screen.queryByText(/Source has no record/)).toBeNull()
      expect(screen.queryByText(/Could not check this start/)).toBeNull()
      expect(post).not.toHaveBeenCalled()
    }
  )

  it("keeps the original start across sidebar navigation when storage writes fail", async () => {
    window.history.replaceState(null, "", "/agents")
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage blocked")
    })
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    const post = vi
      .spyOn(agentsApi, "startSession")
      .mockRejectedValue(new Error("reply lost"))
    const poll = vi
      .spyOn(agentsApi, "getStart")
      .mockRejectedValue(new Error("offline"))
    render(
      <BrowserRouter>
        <nav>
          <NavLink to="/activity">Activity</NavLink>
          <NavLink to="/agents">Agents</NavLink>
        </nav>
        <PendingStartsProvider>
          <Routes>
            <Route path="agents/:sessionId?" element={<AgentsPage />} />
            <Route path="activity" element={<h1>Activity</h1>} />
          </Routes>
        </PendingStartsProvider>
      </BrowserRouter>
    )
    const launch = { name: "Start a session on devbox" }
    fireEvent.click(await screen.findByRole("button", launch))
    fireEvent.change(await screen.findByLabelText("First message"), {
      target: { value: "Private draft" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Send" }))
    await waitFor(() => expect(poll).toHaveBeenCalled())
    const key = "client:" + post.mock.calls[0][1].request_id
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" })
    fireEvent.click(screen.getByRole("link", { name: "Activity" }))
    await screen.findByRole("heading", { name: "Activity" })
    poll.mockClear()
    fireEvent.click(screen.getByRole("link", { name: "Agents" }))
    fireEvent.click(await screen.findByRole("button", launch))
    expect(poll).toHaveBeenCalledWith(key)
    const message = (await screen.findByLabelText(
      "First message"
    )) as HTMLTextAreaElement
    expect(message.value).toBe("")
    expect(message.disabled).toBe(true)
    expect(JSON.stringify(window.history.state)).not.toContain("Private draft")
    fireEvent.click(screen.getByRole("button", { name: "Starting…" }))
    expect(post).toHaveBeenCalledTimes(1)
  })

  it("recovers a lost start after reloading each agent dialog history entry", async () => {
    window.history.replaceState(null, "", "/agents")
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage blocked")
    })
    const agent = session({ task: "Existing work", workstation_id: MINE.id })
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE], items: [agent] })
    )
    vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...agent,
      access: "owner",
      messages: [],
    } as AgentDetail)
    const post = vi
      .spyOn(agentsApi, "startSession")
      .mockRejectedValue(new Error("reply lost"))
    const poll = vi
      .spyOn(agentsApi, "getStart")
      .mockRejectedValue(new Error("offline"))
    function mount() {
      render(
        <BrowserRouter>
          <PendingStartsProvider>
            <Routes>
              <Route path="agents/:sessionId?" element={<AgentsPage />} />
            </Routes>
          </PendingStartsProvider>
        </BrowserRouter>
      )
    }
    mount()
    const launch = { name: "Start a session on devbox" }
    fireEvent.click(await screen.findByRole("button", launch))
    fireEvent.change(await screen.findByLabelText("First message"), {
      target: { value: "Private draft" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Send" }))
    await waitFor(() => expect(poll).toHaveBeenCalled())
    const key = "client:" + post.mock.calls[0][1].request_id
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" })
    fireEvent.click(await screen.findByText("Existing work"))

    async function reload(path: string) {
      await waitFor(() => expect(window.location.pathname).toBe(path))
      expect(JSON.stringify(window.history.state)).not.toContain(
        "Private draft"
      )
      cleanup()
      poll.mockClear()
      mount()
      await waitFor(() => expect(poll).toHaveBeenCalledWith(key))
    }
    await reload("/agents/s-1")
    fireEvent.click(await screen.findByRole("button", { name: "Close agent" }))
    await reload("/agents")
    fireEvent.click(await screen.findByRole("button", launch))
    expect(
      ((await screen.findByLabelText("First message")) as HTMLTextAreaElement)
        .disabled
    ).toBe(true)
    expect(post).toHaveBeenCalledTimes(1)
  })

  it.each([false, true])(
    "recovers a dropped reply after reload with local storage blocked=%s",
    async (blocked) => {
      if (blocked) {
        vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
          throw new Error("storage blocked")
        })
      }
      vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
        directory({ workstations: [MINE] })
      )
      const launches = new Set<string>()
      let saved = ""
      const post = vi
        .spyOn(agentsApi, "startSession")
        .mockImplementation(async (_, body) => {
          saved = blocked
            ? JSON.stringify({
                starts: window.history.state?.["kory-source.agents.v1"],
              })
            : window.localStorage.getItem("kory-source.agents.v1")!
          launches.add(body.request_id)
          throw new Error("reply dropped")
        })
      const poll = vi
        .spyOn(agentsApi, "getStart")
        .mockRejectedValueOnce(new Error("offline"))
        .mockImplementation(async (id) => {
          const [key] = launches
          if (id !== "client:" + key && id !== "r-1")
            throw new Error("wrong key")
          return start({ request_id: key, status: "claimed", claimed_at: NOW })
        })
      page()
      fireEvent.click(
        await screen.findByRole("button", { name: "Start a session on devbox" })
      )
      const box = (await screen.findByLabelText(
        "First message"
      )) as HTMLTextAreaElement
      fireEvent.change(box, { target: { value: "Private draft" } })
      fireEvent.click(screen.getByRole("button", { name: "Send" }))
      const [key] = launches
      expect(JSON.parse(saved).starts["w-mine"]).toBe("client:" + key)
      expect(saved).not.toContain("Private draft")
      await waitFor(() => expect(poll).toHaveBeenCalledWith("client:" + key))
      expect(box.value).toBe("Private draft")
      expect(box.disabled).toBe(true)
      cleanup()
      page()
      fireEvent.click(
        await screen.findByRole("button", { name: "Start a session on devbox" })
      )
      await screen.findByText(/Starting. The workstation is launching/)
      const retry = screen.getByRole("button", { name: "Starting…" })
      expect(retry.hasAttribute("disabled")).toBe(true)
      fireEvent.click(retry)
      poll.mockResolvedValue(
        start({ request_id: key, status: "started", session_id: "s-new" })
      )
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), {
        timeout: 3000,
      })
      expect(poll).toHaveBeenCalledWith("r-1")
      expect(post).toHaveBeenCalledTimes(1)
      expect(launches.size).toBe(1)
    }
  )

  it("keeps the draft on an error and retries an unknown outcome under the same key", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    vi.spyOn(agentsApi, "getStart").mockRejectedValueOnce(
      new Error("API error 404: missing")
    )
    const post = vi
      .spyOn(agentsApi, "startSession")
      .mockRejectedValueOnce(new Error("Failed to fetch"))
      .mockRejectedValueOnce(
        new Error(
          'API error 409: {"detail":{"code":"capacity_exhausted","message":"no free slot"}}'
        )
      )
      .mockResolvedValue(
        start({
          status: "failed",
          code: "repository_unavailable",
          reason: "No free checkout",
        })
      )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    fireEvent.click(
      within(region).getByRole("button", { name: "Start a session on devbox" })
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Start a session",
    })
    const box = within(dialog).getByLabelText(
      "First message"
    ) as HTMLTextAreaElement
    fireEvent.change(box, { target: { value: "Fix the importer" } })

    fireEvent.click(within(dialog).getByRole("button", { name: "Send" }))
    expect((await within(dialog).findByRole("alert")).textContent).toContain(
      "It will not start twice"
    )
    expect(box.value).toBe("Fix the importer")

    expect(box.disabled).toBe(true)
    expect(
      within(dialog).getByLabelText("Repository").hasAttribute("disabled")
    ).toBe(true)
    fireEvent.click(within(dialog).getByRole("button", { name: "Send" }))
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2))
    // The lost reply is retried under the same key, so Source reconciles it.
    expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1])
    await waitFor(() =>
      expect(within(dialog).getByRole("alert").textContent).toContain(
        "no free session slot"
      )
    )
    expect(box.value).toBe("Fix the importer")
    expect(box.disabled).toBe(false)
    fireEvent.change(box, { target: { value: "Edited draft" } })

    // A refusal created nothing, so the next Send is a new request.
    fireEvent.click(within(dialog).getByRole("button", { name: "Send" }))
    await waitFor(() => expect(post).toHaveBeenCalledTimes(3))
    expect(post.mock.calls[2][1].request_id).not.toBe(
      post.mock.calls[0][1].request_id
    )
    await waitFor(() =>
      expect(within(dialog).getByRole("alert").textContent).toContain(
        "not available on the workstation: No free checkout"
      )
    )
    expect(box.value).toBe("Edited draft")
    // Closing keeps the draft, and the bar says the start failed.
    fireEvent.keyDown(dialog, { key: "Escape" })
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(
      screen.getByRole("region", { name: "Workstation devbox" }).textContent
    ).toContain("Start failed")
    fireEvent.click(
      screen.getByRole("button", { name: "Start a session on devbox" })
    )
    const reopened = await screen.findByRole("dialog", {
      name: "Start a session",
    })
    expect(
      (within(reopened).getByLabelText("First message") as HTMLTextAreaElement)
        .value
    ).toBe("Edited draft")
  })

  it("shows a delayed confirmation as pending and reconciles it after a reload", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE], now: NOW + 100 })
    )
    const post = vi.spyOn(agentsApi, "startSession")
    const poll = vi
      .spyOn(agentsApi, "getStart")
      .mockRejectedValueOnce(new Error("temporary lookup failure"))
      .mockResolvedValue(start({ status: "claimed", claimed_at: NOW }))
    window.localStorage.setItem(
      "kory-source.agents.v1",
      JSON.stringify({
        open: {},
        owner: "__all__",
        box: "__all__",
        starts: { "w-mine": "r-1" },
      })
    )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    await waitFor(() => expect(poll).toHaveBeenCalledWith("r-1"))
    fireEvent.click(
      within(region).getByRole("button", { name: "Start a session on devbox" })
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Start a session",
    })
    expect(
      (within(dialog).getByLabelText("First message") as HTMLTextAreaElement)
        .disabled
    ).toBe(true)
    await waitFor(
      () => expect(dialog.textContent).toContain("it is never sent twice"),
      { timeout: 3000 }
    )
    expect(poll.mock.calls.slice(0, 2)).toEqual([["r-1"], ["r-1"]])
    expect(region.textContent).toContain("Awaiting confirmation")
    expect(
      within(dialog)
        .getByRole("button", { name: "Starting…" })
        .hasAttribute("disabled")
    ).toBe(true)

    poll.mockResolvedValue(
      start({ status: "unconfirmed", code: "not_confirmed", claimed_at: NOW })
    )
    await waitFor(
      () =>
        expect(dialog.textContent).toContain("Source will not send it again"),
      {
        timeout: 3000,
      }
    )
    expect(region.textContent).toContain("Not confirmed")
    expect(
      within(dialog)
        .getByRole("button", { name: "Send" })
        .hasAttribute("disabled")
    ).toBe(true)
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Dismiss this request" })
    )
    fireEvent.change(within(dialog).getByLabelText("First message"), {
      target: { value: "New work" },
    })
    expect(
      within(dialog)
        .getByRole("button", { name: "Send" })
        .hasAttribute("disabled")
    ).toBe(false)
    expect(post).not.toHaveBeenCalled()
  })

  it("keeps a conflicting request locked until dismissed without adopting its session", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    const poll = vi
      .spyOn(agentsApi, "getStart")
      .mockResolvedValue(start({ status: "partial", session_id: "wrong" }))
    const post = vi
      .spyOn(agentsApi, "startSession")
      .mockRejectedValue(
        new Error(
          'API error 409: {"detail":{"code":"request_id_reused","message":"different"}}'
        )
      )
    page()
    const launch = { name: "Start a session on devbox" }
    fireEvent.click(await screen.findByRole("button", launch))
    const box = (await screen.findByLabelText(
      "First message"
    )) as HTMLTextAreaElement
    fireEvent.change(box, { target: { value: "My draft" } })
    fireEvent.click(screen.getByRole("button", { name: "Send" }))
    await screen.findByText(/already used for a different repository/)
    expect(box.value).toBe("My draft")
    expect(box.disabled).toBe(true)
    expect(
      screen.getByRole("button", { name: "Send" }).hasAttribute("disabled")
    ).toBe(true)
    cleanup()
    page()
    fireEvent.click(await screen.findByRole("button", launch))
    await screen.findByText(/already used for a different repository/)
    expect(screen.getByTestId("where").textContent).toBe("/agents")
    expect(poll).not.toHaveBeenCalled()
    expect(post).toHaveBeenCalledTimes(1)
    fireEvent.click(
      screen.getByRole("button", { name: "Dismiss this request" })
    )
    expect(
      screen.getByLabelText("First message").hasAttribute("disabled")
    ).toBe(false)
  })

  it("explains a missing first message after reloading a partial start", async () => {
    const agent = session({ task: "New work", workstation_id: MINE.id })
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE], items: [agent] })
    )
    vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...agent,
      access: "owner",
      messages: [],
    } as AgentDetail)
    vi.spyOn(agentsApi, "getStart").mockResolvedValue(
      start({ status: "partial", session_id: agent.id })
    )
    window.localStorage.setItem(
      "kory-source.agents.v1",
      JSON.stringify({ starts: { [MINE.id]: "r-1" } })
    )
    page()
    const dialog = await screen.findByRole("dialog", { name: "New work" })
    expect(dialog.textContent).toContain("Enter the message again")
    expect(dialog.textContent).not.toContain("ready to send")
    expect(
      (within(dialog).getByLabelText("Message to agent") as HTMLTextAreaElement)
        .value
    ).toBe("")
  })

  it("opens a partly started session with its undelivered message ready to send", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE],
        items: [
          session({ id: "s-new", task: "New work", workstation_id: "w-mine" }),
        ],
      })
    )
    vi.spyOn(agentsApi, "startSession").mockResolvedValue(
      start({ status: "partial", code: "message_failed", session_id: "s-new" })
    )
    vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...session({ id: "s-new", task: "New work", workstation_id: "w-mine" }),
      access: "owner",
      messages: [],
    } as AgentDetail)
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    fireEvent.click(
      within(region).getByRole("button", { name: "Start a session on devbox" })
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Start a session",
    })
    fireEvent.change(within(dialog).getByLabelText("First message"), {
      target: { value: "Fix the importer" },
    })
    fireEvent.click(within(dialog).getByRole("button", { name: "Send" }))
    const agent = await screen.findByRole("dialog", { name: "New work" })
    expect(
      (within(agent).getByLabelText("Message to agent") as HTMLTextAreaElement)
        .value
    ).toBe("Fix the importer")
    expect(within(agent).getByRole("status").textContent).toContain(
      "first message was not delivered"
    )
    expect(screen.getByTestId("where").textContent).toBe("/agents/s-new")
  })

  it("marks a session without a mailbox and turns its composer off with the reason", async () => {
    const reason =
      "this session is listed but cannot receive messages: its owner's account has no free address"
    const listed = session({
      id: "s-listed-1",
      task: "Still working",
      workstation_id: "w-mine",
      messaging: "unavailable",
      messaging_reason: reason,
      can_message: false,
    })
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE], items: [listed] })
    )
    vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...listed,
      access: "owner",
      messages: [],
    } as AgentDetail)
    const send = vi.spyOn(agentsApi, "sendAgentMessage")
    page()
    const row = (await screen.findByText("Still working")).closest("button")!
    expect(within(row).getByText("Can't receive messages")).toBeTruthy()
    fireEvent.click(row)
    const dialog = await screen.findByRole("dialog", { name: "Still working" })
    await waitFor(() =>
      expect(within(dialog).getByText("Can't receive messages")).toBeTruthy()
    )
    expect(
      within(dialog).getByText(
        "This session is listed but cannot receive messages: its owner's account has no free address."
      )
    ).toBeTruthy()
    expect(
      (within(dialog).getByLabelText("Message to agent") as HTMLTextAreaElement)
        .disabled
    ).toBe(true)
    expect(
      (
        within(dialog).getByRole("button", {
          name: "Send message",
        }) as HTMLButtonElement
      ).disabled
    ).toBe(true)
    expect(send).not.toHaveBeenCalled()
  })

  it("opens an agent in a dialog from a row or a direct link, and Escape returns", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE],
        items: [
          session({
            id: "mine-1",
            task: "Fix importer",
            workstation_id: "w-mine",
          }),
        ],
      })
    )
    const detail = vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...session({ id: "mine-1", task: "Fix importer", workstation: "devbox" }),
      access: "owner",
      messages: [
        {
          id: "m-1",
          client_message_id: "ui-m-1",
          to: "mine-1",
          mode: "interrupt",
          body: "Earlier message",
          status: "accepted",
          status_reason: "",
          sender: {
            kind: "human",
            sub: ME,
            owner: ME,
            model: "",
            session: "",
            client: "",
          },
          attempts: 1,
          created_at: NOW,
          last_delivered_at: NOW,
          acked_at: NOW,
          expires_at: NOW + 86400,
        },
      ],
    } as AgentDetail)
    const first = page()
    const row = (await screen.findByText("Fix importer")).closest("button")!
    row.focus()
    fireEvent.click(row)
    const dialog = await screen.findByRole("dialog", { name: "Fix importer" })
    expect(screen.getByTestId("where").textContent).toBe("/agents/mine-1")
    expect(detail).toHaveBeenCalledWith("mine-1")
    // History, delivery status, the interrupt mode and the composer are all there.
    expect(dialog.textContent).toContain("Earlier message")
    expect(dialog.textContent).toContain("Delivered to router")
    expect(dialog.textContent).toContain("Interrupt active turn")
    expect(within(dialog).getByLabelText("Message to agent")).toBeTruthy()
    expect(
      within(dialog).getByText("Sending as you. The agent sees your identity.")
    ).toBeTruthy()
    expect(dialog.contains(document.activeElement)).toBe(true)

    fireEvent.keyDown(dialog, { key: "Escape" })
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(screen.getByTestId("where").textContent).toBe("/agents")
    await waitFor(() => expect(document.activeElement).toBe(row))
    first.unmount()

    // A direct link opens the same dialog.
    page("/agents/mine-1")
    expect(
      await screen.findByRole("dialog", { name: "Fix importer" })
    ).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Close agent" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
  })
})

describe("ticket dispatcher", () => {
  const TWO_REPOS = [
    {
      key: "example/service",
      label: "example/service",
      available: true,
      reason: "",
    },
    { key: "example/web", label: "example/web", available: true, reason: "" },
  ]

  it("shows no ticket control on a workstation without the feature", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    expect(
      within(region).queryByRole("button", { name: /^Ticket execution on/ })
    ).toBeNull()
    expect(region.textContent).not.toContain("Takes tickets")
  })

  it("lists enabled repositories, including one the box no longer offers", () => {
    expect(
      ticketRepositories(
        workstation({
          repositories: TWO_REPOS,
          ticket_execution: {
            can_enable: true,
            can_revoke: true,
            repositories: ["example/web", "example/retired"],
          },
        })
      )
    ).toEqual([
      { key: "example/service", label: "example/service", enabled: false },
      { key: "example/web", label: "example/web", enabled: true },
      { key: "example/retired", label: "example/retired", enabled: true },
    ])
  })

  it("enables and revokes ticket execution per repository", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [
          workstation({
            repositories: TWO_REPOS,
            ticket_execution: {
              can_enable: true,
              can_revoke: true,
              repositories: [],
            },
          }),
        ],
      })
    )
    const put = vi
      .spyOn(agentsApi, "setTicketExecution")
      .mockResolvedValueOnce({
        can_enable: true,
        can_revoke: true,
        repositories: ["example/web"],
      })
      .mockResolvedValueOnce({
        can_enable: true,
        can_revoke: true,
        repositories: [],
      })
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    const control = within(region).getByRole("button", {
      name: "Ticket execution on devbox",
    })
    expect(control.getAttribute("title")).toBe("Ticket execution off")
    control.focus()
    fireEvent.click(control)
    const dialog = await screen.findByRole("dialog", {
      name: "Ticket execution",
    })
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: "Enable ticket execution for example/web",
      })
    )
    expect(put).toHaveBeenLastCalledWith("w-mine", {
      repository: "example/web",
      enabled: true,
    })
    await within(dialog).findByRole("button", {
      name: "Revoke ticket execution for example/web",
    })
    expect(region.textContent).toContain("Takes tickets")
    expect(control.getAttribute("title")).toBe(
      "Ticket execution on for 1 repository"
    )
    // The other repository is untouched.
    expect(
      within(dialog).getByRole("button", {
        name: "Enable ticket execution for example/service",
      })
    ).toBeTruthy()

    fireEvent.click(
      within(dialog).getByRole("button", {
        name: "Revoke ticket execution for example/web",
      })
    )
    expect(put).toHaveBeenLastCalledWith("w-mine", {
      repository: "example/web",
      enabled: false,
    })
    await within(dialog).findByRole("button", {
      name: "Enable ticket execution for example/web",
    })
    fireEvent.keyDown(dialog, { key: "Escape" })
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    await waitFor(() => expect(document.activeElement).toBe(control))
  })

  it("shows a dedicated workstation as always taking tickets, with no switch", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [
          workstation({
            repositories: TWO_REPOS,
            dedicated: true,
            ticket_execution: {
              always_on: true,
              can_enable: false,
              can_revoke: false,
              repositories: ["example/service"],
              eligible_repositories: ["example/service"],
            },
          }),
        ],
      })
    )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    expect(region.textContent).toContain("Takes tickets")
    const control = within(region).getByRole("button", {
      name: "Ticket execution on devbox",
    })
    expect(control.getAttribute("title")).toBe(
      "Dedicated pool, always takes tickets"
    )
    fireEvent.click(control)
    const dialog = await screen.findByRole("dialog", {
      name: "Ticket execution",
    })
    within(dialog).getByText("Dedicated pool, always takes tickets")
    const listed = within(dialog).getAllByRole("listitem")
    expect(listed.map((row) => row.textContent)).toEqual([
      "example/serviceAlways on",
    ])
    expect(
      within(dialog).queryByRole("button", { name: /Enable|Revoke/ })
    ).toBeNull()
    expect(dialog.textContent).not.toContain("off until enabled")
    expect(dialog.textContent).not.toContain("not change it")
  })

  it("says why a dedicated workstation with a refused owner takes no tickets", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        is_admin: true,
        workstations: [
          workstation({
            dedicated: true,
            ticket_execution: {
              always_on: false,
              can_enable: false,
              can_revoke: false,
              repositories: [],
              eligible_repositories: ["example/service"],
            },
          }),
        ],
      })
    )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    expect(region.textContent).not.toContain("Takes tickets")
    fireEvent.click(
      within(region).getByRole("button", { name: "Ticket execution on devbox" })
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Ticket execution",
    })
    expect(dialog.textContent).toContain("it takes no tickets")
    expect(dialog.textContent).not.toContain("off until enabled")
    expect(dialog.textContent).not.toContain("not change it")
  })

  it("shows a refused change and only the actions the viewer may take", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [
          workstation({
            repositories: TWO_REPOS,
            ticket_execution: {
              can_enable: false,
              can_revoke: true,
              repositories: ["example/service"],
            },
          }),
        ],
      })
    )
    vi.spyOn(agentsApi, "setTicketExecution").mockRejectedValue(
      new Error('API error 403: {"detail":{"code":"forbidden","message":""}}')
    )
    page()
    const region = await screen.findByRole("region", {
      name: "Workstation devbox",
    })
    fireEvent.click(
      within(region).getByRole("button", { name: "Ticket execution on devbox" })
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Ticket execution",
    })
    expect(
      within(dialog).queryByRole("button", {
        name: "Enable ticket execution for example/web",
      })
    ).toBeNull()
    expect(dialog.textContent).toContain("but not enable it")
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: "Revoke ticket execution for example/service",
      })
    )
    expect((await within(dialog).findByRole("alert")).textContent).toBe(
      "You are not allowed to revoke ticket execution on this workstation."
    )
    // The setting stays as the server last reported it.
    expect(
      within(dialog).getByRole("button", {
        name: "Revoke ticket execution for example/service",
      })
    ).toBeTruthy()
  })

  it("links a pull request only when it is an http(s) URL", () => {
    expect(prReference("https://example.com/acme/app/pull/12")).toEqual({
      href: "https://example.com/acme/app/pull/12",
      label: "PR #12",
    })
    expect(prReference("42")).toEqual({ href: null, label: "PR #42" })
    expect(prReference("javascript:alert(1)")).toEqual({
      href: null,
      label: "javascript:alert(1)",
    })
  })

  it("shows the agent's ticket assignment with a safe pull request link", async () => {
    const working = session({
      id: "s-ticket",
      task: "Dispatched work",
      workstation_id: "w-mine",
    })
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE], items: [working] })
    )
    vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...working,
      access: "owner",
      messages: [],
      ticket_assignment: {
        status: "in_review",
        pr: "https://example.com/acme/app/pull/7",
        stall_reason: "waiting for checks",
      },
    } as AgentDetail)
    page("/agents/s-ticket")
    const dialog = await screen.findByRole("dialog", {
      name: "Dispatched work",
    })
    const info = await within(dialog).findByRole("region", {
      name: "Ticket assignment",
    })
    expect(info.textContent).toContain("In review")
    expect(info.textContent).toContain("Stalled: waiting for checks")
    const link = within(info).getByRole("link", { name: "PR #7" })
    expect(link.getAttribute("href")).toBe(
      "https://example.com/acme/app/pull/7"
    )
    expect(link.getAttribute("target")).toBe("_blank")
    expect(link.getAttribute("rel")).toBe("noreferrer noopener")
  })

  it("shows no ticket assignment when the detail has none", async () => {
    const plain = session({ id: "s-plain", task: "Plain work" })
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ items: [plain] })
    )
    vi.spyOn(agentsApi, "getAgent").mockResolvedValue({
      ...plain,
      access: "owner",
      messages: [],
      ticket_assignment: null,
    } as AgentDetail)
    page("/agents/s-plain")
    const dialog = await screen.findByRole("dialog", { name: "Plain work" })
    await within(dialog).findByLabelText("Message to agent")
    expect(
      within(dialog).queryByRole("region", { name: "Ticket assignment" })
    ).toBeNull()
  })
})

describe("status filter", () => {
  const names = () =>
    screen.queryAllByRole("region").map((r) => r.getAttribute("data-group"))

  function mixed() {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE, EMPTY_INACTIVE],
        items: [
          // A live session on an inactive box does not make the box online.
          session({ id: "s-idle", workstation_id: EMPTY_INACTIVE.id }),
          session({ id: "s-old", workstation: "laptop" }),
          session({ id: "s-lost" }),
        ],
      })
    )
  }

  async function choose(option: string) {
    const trigger = screen.getByRole("combobox", { name: "Status" })
    fireEvent.keyDown(trigger, { key: "ArrowDown" })
    fireEvent.click(await screen.findByRole("option", { name: option }))
  }

  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView ??= () => {}
  })

  it("opens on Online with unverified groups, and remembers another choice", async () => {
    mixed()
    // Choices saved before the filter existed have no status.
    window.localStorage.setItem(PREFS, JSON.stringify({ owner: "__all__" }))
    const first = page()
    await screen.findByRole("region", { name: "Workstation devbox" })
    expect(names()).toEqual(["ws:w-mine", "box:laptop", "unknown-box"])

    await choose("Inactive")
    expect(names()).toEqual(["ws:w-idle"])
    first.unmount()
    page()
    await screen.findByRole("region", { name: "Workstation sleeper" })
    expect(names()).toEqual(["ws:w-idle"])

    await choose("All")
    expect(names()).toHaveLength(4)
  })

  it("names the filter that hides everything and offers all statuses", async () => {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [EMPTY_INACTIVE] })
    )
    page()
    await screen.findByText("No workstations are online.")
    fireEvent.click(screen.getByRole("button", { name: "Show all statuses" }))
    expect(names()).toEqual(["ws:w-idle"])
  })
})

describe("accounts and reserve", () => {
  const ACCOUNT = {
    provider: "claude",
    id: "acct-1",
    label: "Main",
    plan: "Max",
    signed_in: true,
    models: ["example-model-1"],
    reserve: { session: 10, weekly: 70 },
    windows: [
      {
        id: "session",
        label: "Session",
        percent: 42.5,
        window_minutes: 300,
        resets_at: NOW + 2 * 3600,
        scope: null,
        reserve_kind: "session" as const,
      },
      {
        id: "weekly",
        label: "Weekly",
        percent: 85,
        window_minutes: 10080,
        resets_at: NOW - 600,
        scope: null,
        reserve_kind: "weekly" as const,
      },
      {
        id: "member",
        label: "Spend limit",
        percent: 5,
        window_minutes: null,
        resets_at: null,
        scope: null,
        reserve_kind: null,
      },
    ],
  }
  function pool(fields: Partial<WorkstationPool>): WorkstationPool {
    return {
      workstation_id: "w-mine",
      dedicated: false,
      reserve_percent: 50,
      report: {
        version: 1,
        read_at: NOW - 240,
        received_at: NOW - 5,
        overall: {
          session: { percent: 33, estimated: true },
          week: { percent: 61, estimated: false },
        },
        accounts: [ACCOUNT],
      },
      now: NOW,
      ...fields,
    }
  }

  async function openPool(value: WorkstationPool) {
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    vi.spyOn(agentsApi, "getWorkstationPool").mockResolvedValue(value)
    page()
    const gear = await screen.findByRole("button", {
      name: "Accounts and reserve on devbox",
    })
    gear.focus()
    fireEvent.click(gear)
    return { gear, dialog: await screen.findByRole("dialog") }
  }
  const hatches = (el: HTMLElement) =>
    within(el)
      .queryAllByRole("img")
      .map((i) => i.getAttribute("aria-label"))

  it("shows the gear only where the viewer may manage the workstation", async () => {
    showAllStatuses()
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({
        workstations: [MINE, { ...THEIRS, can_manage: false }],
        items: [session({ id: "s-old", workstation: "laptop" })],
      })
    )
    page()
    await screen.findByRole("region", { name: "Workstation laptop" })
    expect(
      screen
        .getAllByRole("button", { name: /^Accounts and reserve on/ })
        .map((b) => b.getAttribute("aria-label"))
    ).toEqual(["Accounts and reserve on devbox"])
  })

  it("shows the totals as sent and hatches the larger reserve per account", async () => {
    const { gear, dialog } = await openPool(pool({}))
    const overall = await within(dialog).findByRole("region", {
      name: "Overall usage",
    })
    expect(overall.textContent).toContain("Session≈33%")
    expect(overall.textContent).toContain("Week61%")
    expect(hatches(overall)).toEqual([
      "Reserve: last 50% kept unused",
      "Reserve: last 50% kept unused",
    ])
    const account = within(dialog).getByRole("region", {
      name: "Claude (Main)",
    })
    expect(account.textContent).toContain("Max")
    expect(account.textContent).toContain("Signed in")
    expect(account.textContent).toContain("42.5% · resets in 2 h")
    expect(account.textContent).toContain("Weekly · stale")
    // Personal 50 over the account's 10; the account's 70 over 50; none on spend.
    expect(hatches(account)).toEqual([
      "Reserve: last 50% kept unused",
      "Reserve: last 70% kept unused",
    ])
    expect(dialog.textContent).toContain("Read 4 min ago")
    fireEvent.keyDown(dialog, { key: "Escape" })
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(document.activeElement).toBe(gear)
  })

  it("saves a whole number from 0 to 100 and keeps a refused draft", async () => {
    const { dialog } = await openPool(pool({}))
    const put = vi
      .spyOn(agentsApi, "setWorkstationReserve")
      .mockRejectedValueOnce(new Error("API error 500: broken"))
      .mockResolvedValueOnce(pool({ reserve_percent: 20 }))
    const input = (await within(dialog).findByLabelText(
      "Personal reserve (%)"
    )) as HTMLInputElement
    const button = within(dialog).getByRole("button", { name: "Save" })
    expect(input.value).toBe("50")
    expect(button).toHaveProperty("disabled", true)
    for (const bad of ["101", "-1", "2.5", ""]) {
      fireEvent.change(input, { target: { value: bad } })
      expect(button).toHaveProperty("disabled", true)
      expect(dialog.textContent).toContain("Enter a whole number from 0 to 100")
    }
    fireEvent.change(input, { target: { value: "20" } })
    fireEvent.click(button)
    await within(dialog).findByRole("alert")
    expect(input.value).toBe("20")
    fireEvent.click(button)
    await within(dialog).findByText("Saved")
    expect(put.mock.calls).toEqual([
      ["w-mine", 20],
      ["w-mine", 20],
    ])
    expect(hatches(dialog)[0]).toBe("Reserve: last 20% kept unused")
  })

  it("gives a dedicated pool no reserve field and only the accounts' own hatch", async () => {
    const { dialog } = await openPool(
      pool({ dedicated: true, reserve_percent: null })
    )
    await within(dialog).findByText("Dedicated pool, no reserve")
    expect(within(dialog).queryByLabelText("Personal reserve (%)")).toBeNull()
    expect(hatches(dialog)).toEqual([
      "Reserve: last 10% kept unused",
      "Reserve: last 70% kept unused",
    ])
  })

  it("says when a workstation has reported nothing, or cannot be read", async () => {
    const { dialog } = await openPool(pool({ report: null }))
    await within(dialog).findByText(
      "This workstation has not reported its accounts."
    )
    expect(within(dialog).getByLabelText("Personal reserve (%)")).toBeTruthy()
    cleanup()
    vi.restoreAllMocks()
    vi.spyOn(agentsApi, "listAgents").mockResolvedValue(
      directory({ workstations: [MINE] })
    )
    vi.spyOn(agentsApi, "getWorkstationPool").mockRejectedValue(
      new Error('API error 403: {"detail":"no"}')
    )
    page()
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Accounts and reserve on devbox",
      })
    )
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Only the workstation's owner and Source admins"
    )
  })

  it("never dates a reading after it arrived, and parses only whole percents", () => {
    const report = pool({}).report!
    expect(readingTime({ ...report, read_at: NOW + 900 })).toBe(NOW - 5)
    expect(["0", "100", " 7 ", "1e1", "101", ""].map(parseReserve)).toEqual([
      0,
      100,
      7,
      null,
      null,
      null,
    ])
  })
})
