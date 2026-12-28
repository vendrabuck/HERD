// In place of the stored canvas's signature while no answer says which one is stored.
// No canvas has this signature.
export const UNKNOWN_STORED = "";

/**
 * What the editor knows of the canvas stored as a fork's draft: its signature
 * (`canvasSignature`), and the draft PUTs that may still replace it.
 */
export class StoredForkCanvas {
  // The last signature persisted (or seeded as the baseline), or UNKNOWN_STORED. null means
  // "no baseline yet": autosave stays inert until it is seeded on first enable.
  private signature: string | null = null;
  // The newest draft PUT's sequence number.
  private sentSeq = 0;
  // The newest draft PUT that has been settled, or that a settled Commit came after.
  private settledSeq = 0;
  // The draft PUTs with no answer yet, by their sequence numbers.
  private readonly unanswered = new Map<number, Promise<void>>();

  hasBaseline(): boolean {
    return this.signature !== null;
  }

  setBaseline(signature: string | null): void {
    this.signature = signature;
  }

  /** The last canvas known to be stored is this one, whatever is still on its way. */
  isLastKnown(signature: string): boolean {
    return signature === this.signature;
  }

  /**
   * THE answer to "is this canvas the stored one?". A draft still on its way that was sent
   * after the stored canvas may replace it, so until its answer nobody can say.
   */
  isStored(signature: string): boolean {
    const newerOut = [...this.unanswered.keys()].some((seq) => seq > this.settledSeq);
    return this.isLastKnown(signature) && !newerOut;
  }

  nextSeq(): number {
    return ++this.sentSeq;
  }

  isNewest(seq: number): boolean {
    return seq === this.sentSeq;
  }

  track(seq: number, answer: Promise<void>): void {
    this.unanswered.set(seq, answer);
  }

  answered(seq: number): void {
    this.unanswered.delete(seq);
  }

  hasUnanswered(): boolean {
    return this.unanswered.size > 0;
  }

  /** Settles once every draft PUT tracked now has been answered. */
  allAnswered(): Promise<void> {
    return Promise.all(this.unanswered.values()).then(() => undefined);
  }

  /**
   * THE way the end of a write changes what is known to be stored: `stored` is the canvas
   * it stored, or UNKNOWN_STORED when no answer says whether it did. `seq` is the draft
   * PUT's own; a Commit has none, and is newer than every draft sent before it ended.
   * A draft settled after a newer write does not say which of the two is stored.
   */
  settle(stored: string, seq?: number): void {
    const late = seq !== undefined && seq <= this.settledSeq;
    if (!late) this.settledSeq = seq ?? this.sentSeq;
    this.signature = late && stored !== this.signature ? UNKNOWN_STORED : stored;
  }
}
