import { describe, it, expect, vi } from "vitest";
import { act, render, screen, fireEvent, within } from "@testing-library/react";
import { TransferList, type TransferItem } from "@/components/ui/TransferList";

const available = [
  { id: "1", label: "Alice", sublabel: "alice@test.com" },
  { id: "2", label: "Bob", sublabel: "bob@test.com" },
  { id: "3", label: "Charlie", sublabel: "charlie@test.com" },
];

const assigned = [
  { id: "4", label: "Diana", sublabel: "diana@test.com" },
];

describe("TransferList", () => {
  it("renders items on both sides", () => {
    render(
      <TransferList
        availableItems={available}
        assignedItems={assigned}
        onAssign={vi.fn()}
        onUnassign={vi.fn()}
      />
    );

    expect(screen.getByText("Alice")).toBeDefined();
    expect(screen.getByText("Bob")).toBeDefined();
    expect(screen.getByText("Charlie")).toBeDefined();
    expect(screen.getByText("Diana")).toBeDefined();
  });

  it("shows custom labels", () => {
    render(
      <TransferList
        availableItems={available}
        assignedItems={assigned}
        onAssign={vi.fn()}
        onUnassign={vi.fn()}
        availableLabel="Not Members"
        assignedLabel="Members"
      />
    );

    expect(screen.getByText("Not Members")).toBeDefined();
    expect(screen.getByText("Members")).toBeDefined();
  });

  it("filters items with search", () => {
    render(
      <TransferList
        availableItems={available}
        assignedItems={assigned}
        onAssign={vi.fn()}
        onUnassign={vi.fn()}
      />
    );

    const searchInputs = screen.getAllByPlaceholderText("Search...");
    fireEvent.change(searchInputs[0], { target: { value: "ali" } });

    // Alice should be visible, Bob and Charlie should be filtered out
    expect(screen.getByText("Alice")).toBeDefined();
    expect(screen.queryByText("Bob")).toBeNull();
    expect(screen.queryByText("Charlie")).toBeNull();
  });

  it("assigns selected items when right arrow clicked", async () => {
    const onAssign = vi.fn(async () => true);
    render(
      <TransferList
        availableItems={available}
        assignedItems={assigned}
        onAssign={onAssign}
        onUnassign={vi.fn()}
      />
    );

    // Select Alice
    const checkboxes = screen.getAllByRole("checkbox");
    fireEvent.click(checkboxes[0]); // Alice

    // Click assign button (right arrow)
    const buttons = screen.getAllByRole("button");
    const assignBtn = buttons[0]; // first button is right arrow
    await act(async () => {
      fireEvent.click(assignBtn);
    });

    expect(onAssign).toHaveBeenCalledWith(["1"]);
  });

  it("unassigns selected items when left arrow clicked", () => {
    const onUnassign = vi.fn();
    render(
      <TransferList
        availableItems={available}
        assignedItems={assigned}
        onAssign={vi.fn()}
        onUnassign={onUnassign}
      />
    );

    // Select Diana (assigned side)
    const checkboxes = screen.getAllByRole("checkbox");
    const dianaCheckbox = checkboxes[checkboxes.length - 1]; // last checkbox
    fireEvent.click(dianaCheckbox);

    // Click unassign button (left arrow)
    const buttons = screen.getAllByRole("button");
    const unassignBtn = buttons[1]; // second button is left arrow
    fireEvent.click(unassignBtn);

    expect(onUnassign).toHaveBeenCalledWith(["4"]);
  });

  it("disables buttons when nothing selected", () => {
    render(
      <TransferList
        availableItems={available}
        assignedItems={assigned}
        onAssign={vi.fn()}
        onUnassign={vi.fn()}
      />
    );

    const buttons = screen.getAllByRole("button");
    expect(buttons[0]).toHaveProperty("disabled", true);
    expect(buttons[1]).toHaveProperty("disabled", true);
  });

  it("shows loading state", () => {
    render(
      <TransferList
        availableItems={[]}
        assignedItems={[]}
        onAssign={vi.fn()}
        onUnassign={vi.fn()}
        isLoading
      />
    );

    expect(screen.getByText("Loading...")).toBeDefined();
  });
});

// Issue #2269: a move takes only the items listed and ticked when the button is
// pressed, and the button says how many that is. Each case runs in both panes.
describe.each([
  { pane: "available", index: 0, to: "assigned" },
  { pane: "assigned", index: 1, to: "available" },
])("a move from the $pane pane takes only what is listed and ticked (issue #2269)", ({ index, to }) => {
  const people: TransferItem[] = [
    { id: "a", label: "admin", sublabel: "root@test.com" },
    { id: "u1", label: "user1", sublabel: "one@test.com" },
    { id: "u2", label: "user2", sublabel: "two@test.com" },
  ];
  // The other pane always lists one item of its own, so a mix-up of the two shows.
  const other: TransferItem[] = [{ id: "z", label: "zoe", sublabel: "zoe@test.com" }];

  function mount(items: TransferItem[] = people) {
    const onAssign = vi.fn(async () => true);
    const onUnassign = vi.fn();
    const ui = (now: TransferItem[], isLoading = false) => (
      <TransferList
        availableItems={index === 0 ? now : other}
        assignedItems={index === 0 ? other : now}
        onAssign={onAssign}
        onUnassign={onUnassign}
        isLoading={isLoading}
      />
    );
    const view = render(ui(items));
    return {
      moved: index === 0 ? onAssign : onUnassign,
      otherMoved: index === 0 ? onUnassign : onAssign,
      setItems: (now: TransferItem[], isLoading?: boolean) => view.rerender(ui(now, isLoading)),
    };
  }

  const search = (text: string, at = index) =>
    fireEvent.change(screen.getAllByPlaceholderText("Search...")[at], { target: { value: text } });
  const box = (label: string) =>
    within(screen.getByText(label).closest("label") as HTMLElement).getByRole("checkbox");
  const tick = (label: string) => fireEvent.click(box(label));
  const moveButton = () => screen.getAllByRole("button")[index];
  /** Presses a move button and lets the page's answer (taken, for an add) arrive. */
  const press = (at = index) =>
    act(async () => {
      fireEvent.click(screen.getAllByRole("button")[at]);
    });

  /** The button says the count in its text and its tooltip, and is live only for one or more. */
  function expectWillMove(count: number) {
    expect(moveButton()).toHaveAttribute("title", `Move ${count} to ${to}`);
    if (count === 0) {
      expect(moveButton().textContent).not.toMatch(/[0-9]/);
      expect(moveButton()).toBeDisabled();
    } else {
      expect(moveButton()).toHaveTextContent(`Move ${count}`);
      expect(moveButton()).toBeEnabled();
    }
  }

  it("with two ticked and a search for one of them, only that one moves", async () => {
    const { moved, otherMoved } = mount();
    tick("admin");
    tick("user2");
    expectWillMove(2);
    search("user2");
    expect(box("user2")).toBeChecked();
    expectWillMove(1);
    await press();
    expect(moved.mock.calls).toEqual([[["u2"]]]);
    expect(otherMoved).not.toHaveBeenCalled();
    expectWillMove(0);
  });

  it("with a search that hides every ticked item, nothing can be moved", async () => {
    const { moved } = mount();
    tick("admin");
    search("user2");
    expect(box("user2")).not.toBeChecked();
    expectWillMove(0);
    await press();
    expect(moved).not.toHaveBeenCalled();
  });

  it("a tick the search hid does not come back when the search is cleared, and one it kept stays", async () => {
    const { moved } = mount();
    tick("admin");
    tick("user2");
    search("user2");
    search("");
    expect(box("admin")).not.toBeChecked();
    expect(box("user1")).not.toBeChecked();
    expect(box("user2")).toBeChecked();
    expectWillMove(1);
    await press();
    expect(moved.mock.calls).toEqual([[["u2"]]]);
  });

  it("the pane says how many ticks were dropped, until the next tick or move there", async () => {
    const { setItems } = mount();
    const said = () => screen.getAllByRole("status").map((s) => s.textContent);
    const inPane = (text: string) => (index === 0 ? [text, ""] : ["", text]);
    tick("admin");
    tick("user1");
    tick("user2");
    expect(said()).toEqual(["", ""]);
    search("user");
    expect(said()).toEqual(inPane("1 ticked item left the list, so it was unticked."));
    search("user2");
    search("");
    expect(said()).toEqual(inPane("2 ticked items left the list, so they were unticked."));
    tick("user1");
    expect(said()).toEqual(["", ""]);
    setItems(people.filter((p) => p.id !== "u1"));
    expect(said()).toEqual(inPane("1 ticked item left the list, so it was unticked."));
    await press();
    expect(said()).toEqual(["", ""]);
    // What a move took leaves the pane without a word: it was not unticked by the page.
    setItems(people.filter((p) => p.id !== "u2"));
    expect(said()).toEqual(["", ""]);
  });

  it("items ticked under a search move with that search still typed", async () => {
    const { moved } = mount();
    search("user");
    tick("user2");
    tick("user1");
    expectWillMove(2);
    await press();
    expect(moved.mock.calls).toEqual([[["u1", "u2"]]]);
  });

  it("a search that matches by the second line keeps the tick", () => {
    mount();
    tick("admin");
    search("ROOT@");
    expect(box("admin")).toBeChecked();
    expectWillMove(1);
  });

  it("a search in the other pane leaves the ticks alone", () => {
    mount();
    tick("admin");
    search("nobody", 1 - index);
    expect(box("admin")).toBeChecked();
    expectWillMove(1);
  });

  it("with ticks in both panes, a move sends its own pane's ticks and leaves the other's, and its search stays", async () => {
    const { moved, otherMoved } = mount();
    search("user");
    tick("user1");
    tick("zoe");
    await press();
    expect(moved.mock.calls).toEqual([[["u1"]]]);
    expect(otherMoved).not.toHaveBeenCalled();
    expectWillMove(0);
    expect(screen.getAllByPlaceholderText("Search...")[index]).toHaveValue("user");
    expect(box("zoe")).toBeChecked();
    await press(1 - index);
    expect(otherMoved.mock.calls).toEqual([[["z"]]]);
    expect(moved).toHaveBeenCalledTimes(1);
  });

  it("a ticked item that a new read takes from the list is not moved, and comes back not ticked", async () => {
    const { moved, setItems } = mount();
    tick("admin");
    tick("user2");
    setItems(people.filter((p) => p.id !== "a"));
    expectWillMove(1);
    setItems(people);
    expect(box("admin")).not.toBeChecked();
    expect(box("user2")).toBeChecked();
    await press();
    expect(moved.mock.calls).toEqual([[["u2"]]]);
  });

  it("a ticked item that a new read renames out of the search is not moved", async () => {
    const { moved, setItems } = mount();
    tick("user2");
    search("user");
    setItems(people.map((p) => (p.id === "u2" ? { ...p, label: "renamed" } : p)));
    expectWillMove(0);
    await press();
    expect(moved).not.toHaveBeenCalled();
  });

  it("a new read of the same items, or Loading in between, keeps the ticks and the search", () => {
    const { setItems } = mount();
    tick("user2");
    search("user");
    setItems(people.map((p) => ({ ...p })), true);
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    setItems(people.map((p) => ({ ...p })));
    expect(box("user2")).toBeChecked();
    expect(screen.getAllByPlaceholderText("Search...")[index]).toHaveValue("user");
    expectWillMove(1);
  });
});

// Issue #2333: the ticks of an add go when the page answers that it was taken, and stay
// when it was refused.
describe("an add's ticks wait for its answer (issue #2333)", () => {
  function mount(onUnassign: (ids: string[]) => void = vi.fn()) {
    const answers: { resolve: (taken: boolean) => void; reject: (err: Error) => void }[] = [];
    const onAssign = vi.fn(
      (_ids: string[]) => new Promise<boolean>((resolve, reject) => answers.push({ resolve, reject })),
    );
    const ui = (now: TransferItem[]) => (
      <TransferList availableItems={now} assignedItems={assigned} onAssign={onAssign} onUnassign={onUnassign} />
    );
    const view = render(ui(available));
    return {
      onAssign,
      setItems: (now: TransferItem[]) => view.rerender(ui(now)),
      answer: (at: number, value: boolean) => act(async () => answers[at].resolve(value)),
      reject: (at: number) => act(async () => answers[at].reject(new Error("lost"))),
    };
  }

  const box = (label: string) =>
    within(screen.getByText(label).closest("label") as HTMLElement).getByRole("checkbox");
  const tick = (label: string) => fireEvent.click(box(label));
  const add = () => screen.getAllByRole("button")[0];
  const remove = () => screen.getAllByRole("button")[1];
  const said = () => screen.getAllByRole("status").map((s) => s.textContent);

  it("a refused add keeps its ticks, and the next press sends what is still listed", async () => {
    const { onAssign, setItems, answer } = mount();
    tick("Alice");
    tick("Bob");
    fireEvent.click(add());
    await answer(0, false);
    expect(box("Alice")).toBeChecked();
    expect(box("Bob")).toBeChecked();
    expect(box("Charlie")).not.toBeChecked();
    expect(said()).toEqual(["", ""]);
    setItems(available.filter((p) => p.label !== "Alice"));
    expect(said()).toEqual(["1 ticked item left the list, so it was unticked.", ""]);
    expect(add()).toHaveTextContent("Move 1");
    fireEvent.click(add());
    expect(said()).toEqual(["", ""]);
    await answer(1, true);
    expect(onAssign.mock.calls).toEqual([[["1", "2"]], [["2"]]]);
    expect(box("Bob")).not.toBeChecked();
  });

  it("an add that was taken drops the ticks it sent and no other", async () => {
    const { answer } = mount();
    tick("Alice");
    tick("Diana");
    fireEvent.click(add());
    expect(box("Alice")).toBeChecked();
    tick("Charlie");
    await answer(0, true);
    expect(box("Alice")).not.toBeChecked();
    expect(box("Bob")).not.toBeChecked();
    expect(box("Charlie")).toBeChecked();
    expect(box("Diana")).toBeChecked();
  });

  it("an item an add took is not said to be unticked when it leaves before the answer", async () => {
    const { setItems, answer } = mount();
    tick("Alice");
    fireEvent.click(add());
    setItems(available.filter((p) => p.label !== "Alice"));
    await answer(0, true);
    expect(said()).toEqual(["", ""]);
  });

  it("an item that leaves before the refusal is counted as unticked, and the rest stay ticked", async () => {
    const { setItems, answer } = mount();
    tick("Alice");
    tick("Bob");
    fireEvent.click(add());
    setItems(available.filter((p) => p.label !== "Alice"));
    await answer(0, false);
    expect(said()).toEqual(["1 ticked item left the list, so it was unticked.", ""]);
    expect(box("Bob")).toBeChecked();
    expect(box("Charlie")).not.toBeChecked();
  });

  it("an add whose promise rejects counts as not taken: the ticks stay and the buttons are freed", async () => {
    const { onAssign, reject } = mount();
    tick("Alice");
    tick("Diana");
    fireEvent.click(add());
    expect(add()).toBeDisabled();
    await reject(0);
    expect(box("Alice")).toBeChecked();
    expect(box("Bob")).not.toBeChecked();
    expect(add()).toBeEnabled();
    expect(remove()).toBeEnabled();
    fireEvent.click(add());
    expect(onAssign.mock.calls).toEqual([[["1"]], [["1"]]]);
  });

  it.each([true, false])("both buttons are disabled until the answer (%s) is there", async (value) => {
    const { onAssign, answer } = mount();
    tick("Alice");
    tick("Diana");
    expect(add()).toBeEnabled();
    expect(remove()).toBeEnabled();
    fireEvent.click(add());
    expect(add()).toBeDisabled();
    expect(remove()).toBeDisabled();
    fireEvent.click(add());
    expect(onAssign).toHaveBeenCalledTimes(1);
    await answer(0, value);
    expect(remove()).toBeEnabled();
    if (value) expect(add()).toBeDisabled();
    else expect(add()).toBeEnabled();
  });

  it("a removal drops its ticks at the press, before any answer", () => {
    const onUnassign = vi.fn(() => new Promise<void>(() => {}));
    mount(onUnassign);
    tick("Alice");
    tick("Diana");
    fireEvent.click(remove());
    expect(onUnassign.mock.calls).toEqual([[["4"]]]);
    expect(box("Diana")).not.toBeChecked();
    expect(box("Alice")).toBeChecked();
    expect(add()).toBeEnabled();
  });
});
