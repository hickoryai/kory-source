# @kory-source/map

Kory Source's zoom map as one package: the engine and its Roadmap, Processes and Work views.
Kory Source mounts the same source (`ui/mira/src/zoom-map`), so a host draws the same map.

## Install

The package is on no registry. Pack it from a commit of the public repository:

```bash
git clone https://github.com/hickoryai/kory-source && cd kory-source
git checkout <commit>
cd ui/mira && npm ci && npm run pack:map   # writes map-package/kory-source-map-0.1.0.tgz
```

Keep that file in the host's repository and depend on it:

```bash
npm install ./vendor/kory-source-map-0.1.0.tgz
```

React 19 is a peer dependency. The rest of its dependencies come from the public npm registry.
A host whose image runs `npm ci` must copy the `vendor` folder in before that step.

## Mount

```tsx
import { ProcessesMap, RoadmapMap, type MapRead } from "@kory-source/map"
import "@kory-source/map/map.css"

const read: MapRead = {
  graph: (window, decision) => host.planGraph(window, decision),
  work: (id) => host.ticket(id),
  milestones: (roadmap) => host.milestones(roadmap),
}

<RoadmapMap read={read} roadmap="river-libraries" />
```

The package makes no request and needs no router. The host answers the three reads, which have
the shapes of Kory Source's `/api/registry/plan/graph` (`docs/plan-graph.md`), its Work item read
and its roadmap milestones read. When a read is rejected:

| Read | The map shows |
|---|---|
| `graph` | its message, with a Retry button |
| `graph`, for older finished work | its message; opening the group again asks again |
| `milestones` | its message, and the roadmap without milestone dates |
| `work` | "The description could not be loaded." on the ticket's page |
The map reads when it mounts and when its time window or `revision` changes. A new `read` object
alone reads nothing: to switch sources, mount the map again with a new `key`.

| Export | Takes, besides `read` |
|---|---|
| `RoadmapMap` | `roadmap`, the key of one of the graph's roadmaps |
| `ProcessesMap` | `linked={{ decision, visit, leave }}`, to open at a decision's ticket |
| `WorkMap` | `onBeyond`, called when the reader zooms out past the root |
| `ZoomMap` | no `read`: the engine alone, for a `graph` the host prepared |

Every view also takes the controller hooks:

| Prop | Does |
|---|---|
| `onController` | gives the `ZoomController`, and `null` when the map goes. Read at mount |
| `start`, `startVisit` | travels to a node id or `t:KEY`, once for each `startVisit`; a place not read yet is waited for |
| `mark` | points out a place; or leave it out and call `mark(id)` of the controller, with `""` to clear |
| `proposed` | draws tickets as "New", then "Filed" with their key |
| `slot` | keeps host content under one place |
| `revision` | a new number reads the graph again without losing the place |

`link` replaces the plain anchor used for Kory Source paths such as `/work/lib-1`:

```tsx
<WorkMap read={read} link={({ to, ...rest }) => <a {...rest} href={`https://source.example.com${to}`} />} />
```

## Looks

The package brings Kory Source's colors, attention color and the Inter font, all inside
`.kory-map`, and writes its lengths in px, so the host's text size does not change it.
Night is the `dark` class on an ancestor, such as `<html class="dark">`. The canvas repaints when
the class of an ancestor changes. Content the host puts in a `slot` gets no style rule of the
package, but it does inherit the map's text and color variables.

The map remembers the chosen time window in `localStorage` under `kory-plan-window`.
