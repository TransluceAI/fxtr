* Left: minimap. show the currently open workflow, with vertical breadcrumbs showing it situated in the job
* Center: trace. detailed trace of the currently open workflow
* Right: detail area. detail panel for when you click to inspect an individual entity, or an array.

Use a light blue highlight in the center pane to indicate that something is opened in the right detail pane. In the shell UI, blue should be reserved to indicate selection. (Custom renderers can use whatever colors they want.)

Prefer to indicate progress/activity with motion, rather than color.

Hover preview cards should disappear when the cursor leaves the trigger even if the cursor is on the preview card, when possible (ie assuming there are no interactive elements in the card). This way, if the user is trying to hover something *behind* the preview card, the preview card will not get in the way.

When a user interaction causes a panel to fetch new data, the loading state should not change the size of the panel. It's better to e.g. gray out the stale data while loading (dramatically enough that it isn't mistaken for fresh), rather than remove all the stale data and just show "loading". This avoids having the panel boundaries jump around.

Scroll targets inside a panel take precedence over sliding the detail view's columns sideways.

## UI text
Show the running invocation count for active runs of every size, including a run of one.
Show zero only while work is queued, when it can signal a stall.
The percentage and running count share one progress-details hover target.

Use American English for UI text (e.g. center, not centre). Sentence case for all user-visible strings: buttons, titles, tooltips, aria-labels and placeholders.

## General design principles (not hard and fast rules—there are trade-offs)
* The minimap/trace should help the user orient, show what they're looking at in the context of the experiment
* j/k keyboard shortcuts should select next/previous item in the currently focused list

## Navigation principles
* When the user clicks a link, they should be able to predict what will happen to the layout (ideally without the aid of the hover highlight)
* The detail view should manage the layout automatically by default (like Miller columns in Finder) for quick browsing.
* Let the user customize layout as desired (like panes in VS Code) so the user can e.g. compare specific things side by side
* Close a pane when it's no longer relevant, unless the user intentionally keeps it. It should be hard to accidentally create a bunch of panel clutter.
* Make it clear "what" exactly the user is looking at in any given pane—is this information about a step in general? an invocation of the step? output of an invocation?

## Parameters for views
* Custom views can take parameters (specified by a link). These might be used to select a subset of the data to show.
* Entity views can also take parameters. The primary use case for entity view parameters is selectors. Selectors work a bit like text fragments in URLs - they tell the view to highlight a specific piece of content. However, fxtr has no concept of a selector; it does not dictate how selectors are represented or displayed. Selectors are just a use case for entity view parameters.
* General stuff for parameters
    * When the value is a short string (e.g. a dim key), show it in the chip in the panel header
    * When the value is not a short string (e.g. a selector), just show the name of the parameter and an x button to clear it.

## Links
* The URL contains the job, the level, the slice, and the panels (their addresses, view params included).
* Use cases for links:
    * Share link with a collaborator
    * A coding agent can write a link to point the user to something
* Opening a link shows where its panels are in the center: the workflow of the first panel's step, scrolled to the step's card, unless the link says where the center is. So a link to a panel alone is enough to point at a step, and a shared link lands on the card its panel is open on. Clicking links in the page never moves the center.
* Views cannot save arbitrary state in the URL - only parameters get saved in the URL.
* Switching jobs makes a new entry in browser history. Opening and closing panels, switching slice picks updates the existing entry in browser history to avoid clutter.
