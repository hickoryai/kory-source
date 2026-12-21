import type { DecisionJob } from "@/lib/api/registry"

/** The Map page address of the job a decision serves. */
export const jobLink = (j: DecisionJob) =>
  `/map?map=${encodeURIComponent(j.map.key)}&job=${encodeURIComponent(j.job.ext_id)}`
