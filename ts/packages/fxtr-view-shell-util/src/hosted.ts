/** Messages between a hub page and its sandboxed viewer. This entry has no runtime dependencies. */

export const READY_MESSAGE = "fxtr-viewer-ready";
/** The page's answer to `READY_MESSAGE`: `{type, config, theme}`, with the frame's `HostedConfig`
 * and the `ViewerTheme` the reader last picked. */
export const CONFIG_MESSAGE = "fxtr-viewer-config";
export const ACTION_MESSAGE = "fxtr-viewer-action";
/** The viewer's colour theme: the system's light or dark preference, or one the reader picked. */
export type ViewerTheme = "system" | "light" | "dark";
/** What a viewer asks of the page around it, in an `ACTION_MESSAGE`: open the job's details
 * page, open another job of the project at `fragment` (the viewer's URL fragment for it), or keep
 * the theme the reader picked. The page opens another job on its own page, since the frame's
 * token and renderers are its job's. The page keeps the theme because the sandboxed frame has no
 * storage of its own. */
export type ViewerAction =
  | { readonly action: "details" }
  | { readonly action: "open-job"; readonly jobId: string; readonly fragment: string }
  | { readonly action: "theme"; readonly theme: ViewerTheme };
/** The frame has something to show: the job, or why it has none. Until then, the page around it
 * shows its own message. */
export const SHOWN_MESSAGE = "fxtr-viewer-shown";

/** The configuration a parent sends to its viewer; URLs resolve on the viewer's origin. */
export interface HostedConfig {
  readonly apiBase: string;
  readonly token: string;
  readonly jobId: string;
  readonly bundle: { readonly baseUrl: string } | null;
  /** Comparison of recorded build and job commits; unknown when build provenance is absent. */
  readonly bundleNote: "commit" | "different-commit" | "unknown-commit" | null;
}

/** The token response, including metadata used only by the parent page. */
export interface ViewerToken extends HostedConfig {
  readonly expiresInSeconds: number;
  readonly sourceBase: string | null;
}
