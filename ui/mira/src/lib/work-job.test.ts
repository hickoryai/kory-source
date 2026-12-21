import { describe, expect, it } from "vitest"

import type { WorkItem, WorkJob } from "@/lib/api/registry"
import { groupByJob, jobPath, rolesWith } from "./work-job"

const item = (id: string, job: WorkJob): WorkItem => ({ id, ticket: id.toUpperCase(), job }) as WorkItem
const placed = (job: string, process: string, title: string): WorkJob => ({
  map: "acme",
  state: "placed",
  job,
  process,
  activity: "Quote",
  title,
})

describe("groupByJob", () => {
  it("lists process, then job, then tickets, with unplaced work last", () => {
    const out = groupByJob([
      item("a-1", placed("j1", "Sales", "Send the quote")),
      item("a-2", placed("j1", "Sales", "Send the quote")),
      item("a-3", placed("j2", "Sales", "Follow up")),
      item("a-4", placed("j3", "Support", "Answer the phone")),
      item("a-5", { map: "acme", state: "suggested", job: "j2", title: "Follow up" }),
      item("a-6", { map: "acme", state: "unplaced" }),
    ])
    expect(out.map((p) => p.title)).toEqual(["Sales", "Support", "Not placed"])
    expect(out[0].jobs.map((j) => [j.title, j.rows.length])).toEqual([
      ["Send the quote", 2],
      ["Follow up", 1],
    ])
    expect(out[2].jobs).toHaveLength(1)
    expect(out[2].jobs[0].rows.map((r) => r.id)).toEqual(["a-5", "a-6"])
  })
})

describe("groupByJob identity and the no-job run", () => {
  it("keeps a process titled Not placed apart from the unplaced section, and no-job work in its own", () => {
    const out = groupByJob([
      item("a-1", { ...placed("j1", "Not placed", "Send the quote"), process_id: "p9" }),
      item("a-2", { map: "acme", state: "none" }),
      item("a-3", { map: "acme", state: "unplaced" }),
    ])
    expect(out.map((p) => [p.id, p.title])).toEqual([
      ["process:p9", "Not placed"],
      ["none", "Serves no job"],
      ["unplaced", "Not placed"],
    ])
  })
})

describe("groupByJob titles", () => {
  it("falls back to the job id when the title is empty", () => {
    const out = groupByJob([item("a-1", { ...placed("j1", "Sales", ""), title: "" })])
    expect(out[0].jobs[0].title).toBe("j1")
  })
})

describe("job labels", () => {
  it("joins the path and finds roles by letter", () => {
    expect(jobPath(placed("j1", "Sales", "Send the quote"))).toBe("Sales › Quote › Send the quote")
    const raci = {
      standard: [
        { role: "Manager", letter: "A", letters: ["A", "C"] },
        { role: "Clerk", letter: "R", letters: ["R"] },
      ],
      variants: {},
      differs: [],
    }
    expect(rolesWith(raci, "A")).toEqual(["Manager"])
    expect(rolesWith(raci, "R")).toEqual(["Clerk"])
    expect(rolesWith(raci, "C")).toEqual(["Manager"])
  })
})
