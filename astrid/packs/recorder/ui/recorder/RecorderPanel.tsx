import type { PanelRenderProps } from '@astrid/editor-sdk';

// Semantic Astrid tokens only: this panel ships inside the editor surface and
// must follow the app's light and dark themes without its own palette.
const ICON_BUTTON = 'flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

/**
 * The Recorder's only surface today: it names the tool and says nothing is
 * recorded yet. Script, rehearsal, take and pickup views arrive as folders
 * beside this file and render inside this same frame.
 */
export function RecorderPanel({ fullscreen }: PanelRenderProps) {
  const inFullscreen = fullscreen?.active === true;
  return (
    <div
      className="flex h-full min-h-0 w-full flex-col bg-background text-foreground"
      data-testid="astrid-recorder-panel"
      data-fullscreen={inFullscreen ? 'true' : undefined}
    >
      <header className="flex shrink-0 items-center gap-2 border-b border-border px-3 py-2">
        <h2 className="text-xs font-medium">Recorder</h2>
        {/* The host owns full screen; the panel only asks for it. In full screen the
            frame's own control is the way back, so this button is not repeated. */}
        {fullscreen && !inFullscreen ? (
          <button
            type="button"
            className={`${ICON_BUTTON} ml-auto`}
            aria-label="Full screen Recorder"
            title="Full screen"
            onClick={() => fullscreen.enter()}
          >
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />
            </svg>
          </button>
        ) : null}
      </header>
      <div className="flex min-h-0 flex-1 items-center justify-center p-6">
        <div className="max-w-sm text-center" data-testid="astrid-recorder-empty-state">
          <p className="text-sm">Nothing recorded yet</p>
          <p className="mt-2 text-xs leading-relaxed text-muted-foreground">
            This is the script tool. Paste a script here, or ask your agent to draft one:
            lines, rehearsals, takes and pickups belong beside the script.
          </p>
        </div>
      </div>
    </div>
  );
}
