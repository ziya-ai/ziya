# Node-Link Renderers: network, force-directed, joint, d3 and chord

Five fences take a JSON spec rather than a diagram language. This page lists
what each one accepts. The same content is available to the model as the
`node_link_diagrams` skill.

| Fence | Use it for | Arrows | Link labels |
|-------|------------|--------|-------------|
| `network` | Topology with named groups | never | no |
| `force-directed` | Directed graph with a spring layout, draggable | always | no |
| `joint` (`jointjs`, `diagram`) | Typed shapes: flowchart, UML, network gear | yes | yes |
| `chord` | Flows between groups, drawn on a circle | default on | no |
| `d3` | Bar, line, scatter and bubble charts from rows | n/a | n/a |

All of them tolerate trailing commas, unquoted keys and single quotes. A `d3`
fence also accepts a JavaScript object expression: `({ type: "bar", ... })`.

## network

```network
{"type": "network", "width": 640, "height": 380,
 "nodes": [{"id": "core", "label": "Core router", "size": 22, "group": "core"},
           {"id": "sw1", "label": "Switch A", "size": 14, "group": "agg"},
           {"id": "h1", "label": "Host 1", "group": "host"},
           {"id": "h2", "label": "Host 2", "group": "host"}],
 "links": [{"source": "core", "target": "sw1", "weight": 6},
           {"source": "sw1", "target": "h1"}, {"source": "sw1", "target": "h2"}],
 "groups": [{"id": "rackA", "label": "Rack A", "members": ["sw1", "h1", "h2"]}],
 "style": {"nodeColors": {"core": "#1f77b4", "agg": "#ff7f0e", "host": "#2ca02c"}}}
```

| Field | Meaning |
|-------|---------|
| `type` | `"network"`. A `network` fence fills it in when omitted. |
| `nodes` | Required array. |
| `links` | Required array (may be empty). `edges` is an alias. |
| node `id` | Required. `name`, `key` and `nodeId` are read when `id` is missing. |
| node `label` | Text shown; defaults to the id. Cut at 28 characters. |
| node `size` | Radius in px, default 10, capped at 15% of the smaller canvas side. |
| node `color` | Fill for this node. |
| node `group` | Key into `style.nodeColors`. |
| node `x`, `y` | Fixed position. Used only when every node has both. |
| link `source`, `target` | Node ids. `from`/`src`/`start` and `to`/`dst`/`dest` are aliases. A link naming an unknown node is dropped. |
| link `weight` | Stroke width in px, default 1, capped at 40. |
| `groups` | `[{id, label, members: [node ids]}]`: a dashed box with a caption around the members. |
| `style` | `nodeColors` (group to colour), `nodeFill`, `nodeStroke`, `labelColor`, `linkColor`, `linkOpacity`, `fontSize`. |
| `width`, `height` | Default 600 x 400. |

Not drawn: arrowheads (`directed` is accepted and ignored), link labels and
per-link colours. Without coordinates the layout is a force simulation; above
80 nodes it is a grid.

## force-directed

```force-directed
{"type": "force-directed", "linkDistance": 70, "charge": -260,
 "nodes": [{"id": "api", "label": "API", "group": 1, "size": 20},
           {"id": "db", "label": "Orders DB", "group": 3, "size": 16},
           {"id": "q", "label": "Queue", "group": 2}, {"id": "w1", "group": 4}],
 "links": [{"source": "api", "target": "db", "value": 16, "color": "#d62728"},
           {"source": "api", "target": "q", "value": 9},
           {"source": "q", "target": "w1"}, {"source": "w1", "target": "db", "value": 4}]}
```

| Field | Meaning |
|-------|---------|
| `type` | `"force-directed"` or `"force"`. |
| `nodes`, `links` | Required, at the top level or under `data`. `nodes` must not be empty. |
| node `id` | Required; falls back to `name`, then `label`. |
| node `label` | Text shown; defaults to the id. Cut at 24 characters. |
| node `group` | Picks one of ten palette colours, or `style.nodeColors[group]`. |
| node `size` | Radius in px, default 8. |
| node `color` | Fill for this node; wins over the group colour. |
| node `fx`, `fy` | Pin the node at that position. |
| link `source`, `target` | Node ids. `from`/`to` and `src`/`dst` are aliases; a number that is not an id is read as a node index. |
| link `value` | Stroke width is its square root. Default 1. |
| link `color` | Stroke for this link. |
| `linkDistance`, `charge`, `collideRadius` | Simulation tuning. Defaults 80, -200, none. |
| `width`, `height` | Default 700 x 500, clamped to 320-2000. |
| `style` | `background` (painted), `nodeColors`, `nodeColor`, `linkColor`, `linkOpacity` (floor 0.5), `labelColor`, `fontSize` (default 10). |

Every link is drawn with an arrowhead; there is no undirected mode. Link
labels are not drawn. The layout differs from one render to the next.

## joint

```joint
{"type": "joint",
 "elements": [{"id": "start", "type": "start", "label": "Start"},
              {"id": "check", "type": "decision", "label": "Valid?"},
              {"id": "proc", "type": "process", "label": "Process order"},
              {"id": "rej", "type": "rect", "label": "Reject",
               "attrs": {"body": {"fill": "#f8d7da", "stroke": "#b02a37"}}}],
 "connections": [{"source": "start", "target": "check"},
                 {"source": "check", "target": "proc", "label": "yes"},
                 {"source": "check", "target": "rej", "label": "no"}]}
```

The body is JSON (`elements` + `connections`, or a native JointJS `cells`
array with `standard.*` types) or a line DSL:

```joint
elements:
a [circle] "Start"
b [rect] "Work" @(200,40) size(140,60)
links:
a -> b "go"
```

| Field | Meaning |
|-------|---------|
| element `id` | Required. In the DSL, word characters only. |
| element `type` (or `shape`) | See the list below; unknown types draw as `rect`. |
| element `label` (or `text`) | Text shown; defaults to the id. |
| element `position` | `{x, y}` or `[x, y]`. Needed only with `autoLayout: false`. |
| element `size` | `{width, height}`. |
| element `attrs.body` | `fill`, `stroke`, `strokeDasharray`. `attrs.label.fill` sets the text colour. |
| element `embeds` | Ids of child elements; makes this element a container. |
| element `ports` | `[{id, position, type, label}]`. |
| connection `source`, `target` | Element id, or `{id, port}`. `from`/`to`, `src`/`dst` and `start`/`end` are aliases. |
| connection `label` | Text on the link. |
| connection `router` | `normal`, `manhattan`, `metro`, `orthogonal`, `oneSide`, `rightAngle`. |
| connection `connector` | `normal`, `rounded`, `smooth`, `jumpover`, `straight`, `curve`. |
| connection `vertices` | `[{x, y}]` waypoints. `attrs.line.strokeDasharray` dashes the line. |
| `autoLayout` | Default true: layered layout, always top to bottom. |
| `grid` | Default true: draws a dot grid. |
| `width`, `height`, `theme`, `interactive` | Canvas options. |

Element types: `rect`, `square`, `circle`, `ellipse`, `diamond`, `hexagon`,
`cylinder`, `actor`; `start`, `end`, `process`, `decision`, `subprocess`,
`manual`, `data`, `document`, `message`; `class`, `interface`, `package`,
`note`, `component`, `module`, `database`, `storage`; `router`, `switch`,
`server`, `firewall`, `cloud`; `resistor`, `capacitor`, `inductor`,
`battery`, `ground`, `voltage_source`, `current_source`, `diode`,
`transistor`.

Known limits: the layout direction cannot be changed (a `layout` field is
accepted and not used; set `autoLayout: false` and position every element
instead). An `actor` label is drawn over the figure. A container's title is
centred in its box and can sit on top of its children's links.

## chord

```chord
{"type": "chord", "directed": false,
 "nodes": [{"id": "EU", "color": "#4e79a7"}, {"id": "US"}, {"id": "APAC"}],
 "links": [{"source": "EU", "target": "US", "value": 40},
           {"source": "US", "target": "APAC", "value": 30},
           {"source": "APAC", "target": "EU", "value": 20}]}
```

| Field | Meaning |
|-------|---------|
| `matrix` + `names` | Square matrix; `matrix[i][j]` is the flow from `names[i]` to `names[j]`. |
| `colors` | Array parallel to `names` (matrix form). |
| `nodes` + `links` | Alternative to the matrix. Nodes are `{id, label, color}` or plain strings; links are `{source, target, value}` with `value` defaulting to 1. Repeated links add up. |
| `directed` | Default true (arrow ribbons). `false` draws symmetric ribbons. |
| `width`, `height` | Default 600. |
| `style` | `background`, `ribbonOpacity`, `hoverOpacity`, `fadeOpacity`, `labelColor`, `fontSize`, `arcStroke`. |

A ribbon takes the colour of its target group. There is no title, legend or
per-link colour. A matrix of zeros shows "No flows to display".

## d3

`d3` is an envelope: the `type` inside the spec selects the renderer.

```d3
{"type": "bar", "data": [{"label": "A", "value": 28}, {"label": "B", "value": 55}]}
```

| Inner spec | Drawn by |
|------------|----------|
| `type` `bar` or `line`, `data: [{label, value, color}]` | basic chart |
| `type` `scatter` or `bubble`, `data: [{x, y, size, label, color}]` | basic chart |
| no `type`, `data: [{label, value}]` | basic chart, as bars |
| `nodes` + `links` | force-directed |
| `type` `treemap`, `sunburst` or `icicle`, `data: {name, value, children}` | Plotly |

Basic chart options: `width` (600), `height` (400), `margin`,
`style.lineColor`, `style.pointColor`. Row aliases: `name`/`category`/`key`
for `label` and `y`/`count`/`amount`/`val` for `value`. One series only, with
no title, axis titles or legend; use Vega-Lite for anything richer.

Known defect: a nested treemap whose branch nodes carry no `value` renders
blank. Give every branch a `value`, or write the chart as a `plotly` fence.
