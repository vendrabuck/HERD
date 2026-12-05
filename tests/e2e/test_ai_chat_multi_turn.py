"""E2E test of the reservation assistant: the multi-turn chat on the reservation
detail modal, the only assistant UI since issue #1338.

Opens the AI Assistant tab of the fixture's own reservation, asks two questions,
and asserts the chat contract: a user and an assistant bubble per turn, the
conversation pill once the first answer lands, the same conversation carried into
the second turn, and Start new conversation clearing the thread and the pill.

What the answer says depends on the stack. The gate, CI, and nightly stacks run the
AI mock (issue #1408), which answers a question with no `herd-ai-mock:` directive
with its DEFAULT_ANSWER and no tool call (infra/ai-mock/ai_mock.py), so there each
assistant bubble is asserted to hold exactly that text. On a stack with a real
model only the chat contract is asserted, not the wording. The test skips only on a
stack with no AI provider, where the modal shows no AI Assistant tab.
"""

import pytest
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from tests.integration._ai_helpers import ai_mock_active, ai_mock_module, ai_provider_configured

WAIT = 30
# A real model can take a while to answer; the AI mock streams its answer in a
# couple of seconds.
ANSWER_WAIT = 120

USER_BUBBLE = (By.CSS_SELECTOR, '[data-testid="bubble-user"]')
ASSISTANT_BUBBLE = (By.CSS_SELECTOR, '[data-testid="bubble-assistant"]')
CONVERSATION_PILL = (By.XPATH, "//dialog[@open]//*[contains(text(), 'Conversation:')]")


def _open_reservations(driver, base_url):
    driver.get(f"{base_url}/reservations")
    WebDriverWait(driver, WAIT).until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//table | //*[contains(text(), 'No reservations')]",
            )
        )
    )


def _ask(driver, question: str, answers_before: int) -> None:
    """Type a question once the input is enabled, send it, and wait for its answer:
    one more assistant bubble than before, and the input enabled again (the turn's
    stream has closed)."""
    wait = WebDriverWait(driver, WAIT)
    input_el = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, '[data-testid="assistant-input"]'))
    )
    input_el.send_keys(question)
    wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, '[data-testid="assistant-send"]'))
    ).click()
    WebDriverWait(driver, ANSWER_WAIT).until(
        lambda d: len(d.find_elements(*ASSISTANT_BUBBLE)) == answers_before + 1
    )
    wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, '[data-testid="assistant-input"]')))


@pytest.mark.seeded_skip_ok(
    "skips only on a stack with no AI provider; the gate, CI, and nightly stacks run "
    "the AI mock (issue #1408)"
)
def test_chat_tab_renders_thread_and_input(admin_browser, base_url, transient_reservation):
    """Two turns in one conversation, then Start new conversation clears it."""
    if not ai_provider_configured():
        pytest.skip("AI provider not configured; assistant tab is hidden")

    _open_reservations(admin_browser, base_url)
    admin_browser.refresh()
    wait = WebDriverWait(admin_browser, WAIT)

    # The fixture's own row, by its short id cell: the assistant answers only the
    # reservation's owner, and the first row of the table may belong to anyone.
    short_id = transient_reservation["id"][:8]
    wait.until(
        EC.element_to_be_clickable((By.XPATH, f"//tbody/tr/td[normalize-space()='{short_id}']"))
    ).click()
    wait.until(
        EC.element_to_be_clickable(
            (By.XPATH, "//dialog[@open]//button[normalize-space()='AI Assistant']")
        )
    ).click()

    # The chat thread and input render, with no conversation yet.
    wait.until(
        EC.visibility_of_element_located((By.CSS_SELECTOR, '[data-testid="assistant-thread"]'))
    )
    assert not admin_browser.find_elements(*CONVERSATION_PILL)

    _ask(admin_browser, "What devices are in this reservation?", answers_before=0)
    assert len(admin_browser.find_elements(*USER_BUBBLE)) == 1
    # The pill renders only after a done frame that carried a conversation id; an
    # error bubble (also an assistant bubble) never sets it.
    pill = wait.until(EC.visibility_of_element_located(CONVERSATION_PILL))
    first_pill_text = pill.text

    _ask(admin_browser, "And how are they connected?", answers_before=1)
    assert len(admin_browser.find_elements(*USER_BUBBLE)) == 2
    # The second turn continued the same conversation.
    assert admin_browser.find_element(*CONVERSATION_PILL).text == first_pill_text

    if ai_mock_active():
        expected = ai_mock_module().DEFAULT_ANSWER
        answers = [b.text.strip() for b in admin_browser.find_elements(*ASSISTANT_BUBBLE)]
        assert answers == [expected, expected], answers

    admin_browser.find_element(By.CSS_SELECTOR, '[data-testid="assistant-reset"]').click()
    wait.until(EC.invisibility_of_element_located(CONVERSATION_PILL))
    assert not admin_browser.find_elements(*USER_BUBBLE)
    assert not admin_browser.find_elements(*ASSISTANT_BUBBLE)
