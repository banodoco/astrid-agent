/**
 * Which tab is recording, and which tab may recover a take: two kinds of Web Lock.
 *
 * - **The capture lock**, one per person and workspace, is held for the whole of
 *   a recording, from before the microphone is asked for until the take is
 *   saved. A second tab that tries to record finds it held and is told so. It
 *   is not per project: a person has one camera and one microphone.
 * - **A take lock**, one per take, is held by the tab that is writing that take,
 *   and taken *before* the take exists. So a take that is marked `recording` and
 *   whose lock is free belongs to no tab: the one that was writing it is gone,
 *   and whoever takes the lock may recover it. A lock held by a tab that closes,
 *   crashes or is killed is released by the browser, which is the whole point.
 *
 * Both are taken with `ifAvailable`, so a tab never waits for another's
 * recording: it is told, now, that it cannot have the lock.
 */

/** The part of `navigator.locks` this pack uses. */
export interface LockManagerLike {
  request(
    name: string,
    options: { readonly ifAvailable: true },
    callback: (lock: unknown) => Promise<unknown>,
  ): Promise<unknown>;
}

/** A lock this tab holds. Releasing twice is harmless. */
export interface HeldLock {
  release(): void;
}

/** The lock name of one person's capture in one workspace. Ids are opaque, so they are encoded, never parsed. */
export function captureLockName(scope: { readonly personId: string; readonly workspaceId: string }): string {
  return `astrid.recorder.capture/${encodeURIComponent(scope.personId)}/${encodeURIComponent(scope.workspaceId)}`;
}

/** The lock name of one take. */
export function takeLockName(takeId: string): string {
  return `astrid.recorder.take/${encodeURIComponent(takeId)}`;
}

/**
 * The lock name of adding one take to Astrid. Held for the whole of an add, so a
 * second tab that tries the same take is told it is being added elsewhere. A tab
 * that closes mid-add releases it, and the next tab continues from what was stored.
 */
export function addLockName(takeId: string): string {
  return `astrid.recorder.add/${encodeURIComponent(takeId)}`;
}

/**
 * Take `name` if nobody holds it, and hold it until {@link HeldLock.release};
 * otherwise `null`, at once.
 */
export function tryLock(locks: LockManagerLike, name: string): Promise<HeldLock | null> {
  return new Promise((resolve, reject) => {
    let release!: () => void;
    const released = new Promise<void>((done) => {
      release = done;
    });
    locks
      .request(name, { ifAvailable: true }, async (lock) => {
        if (!lock) {
          resolve(null);
          return;
        }
        resolve({ release });
        await released;
      })
      .catch(reject);
  });
}
