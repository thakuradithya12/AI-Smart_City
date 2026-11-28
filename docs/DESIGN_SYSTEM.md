# AI Smart City design system

The live site uses a cool civic palette: deep navy structure, teal actions, a pale blue-gray canvas, white surfaces, and restrained semantic status colors. The city-line motif stays static and faint behind content. Tokens live together in `static/css/site.css` under `:root`; component rules consume the shared aliases so a palette change stays centralized.

## Tokens

| Group | Tokens | Use |
| --- | --- | --- |
| Color | `--color-evergreen`, `--color-terracotta`, `--color-terracotta-soft`, `--color-ink`, `--color-muted`, `--color-canvas`, `--color-surface`, `--color-surface-low`, `--color-surface-mid`, `--color-line`, `--color-line-strong` | Navy and teal brand roles, text, surfaces and boundaries |
| State | `--color-success`, `--color-success-soft`, `--color-warning`, `--color-warning-soft`, `--color-error`, `--color-error-soft` | Status badges and feedback; status text remains explicit |
| Type | `--type-body`, `--type-small`, `--type-label` | Body, secondary text and compact labels |
| Space | `--space-1`, `--space-2`, `--space-3`, `--space-4`, `--space-6`, `--space-8` | Quarter-rem spacing scale |
| Radius | `--radius-control`, `--radius-card`, `--radius-panel` | Inputs, cards and larger panels |

Typography uses the operating system stack (`system-ui`, `-apple-system`, `Segoe UI`) so there are no remote font requests or font licensing dependencies. Complaint identifiers use a local monospace stack. Icons are text or CSS marks; no icon runtime is loaded.

Bootstrap was not used by the live templates: their controls and layout use the project's own component classes. Its stylesheet was removed from `templates/base.html`; the repository's historical vendor files are retained but not loaded. Bootstrap-specific selectors were checked in the templates before removal.

The updated styles pass the local template/accessibility tests. A screenshot check of the latest render and dedicated 360 px mobile and 1280 px desktop visual passes remain pending because the browser was under active user control. There is no Bootstrap stylesheet transfer from the live base template.
