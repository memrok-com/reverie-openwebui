"""Headless stock Open WebUI journey for the isolated compatibility fixture."""
import json
import re
import time
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright

if __package__:
    from .inside import RECALL_DATE, SOURCE_DATE, UPGRADE_RECALL_DATE
else:
    from inside import RECALL_DATE, SOURCE_DATE, UPGRADE_RECALL_DATE


def check(base, prompts, password, collect, checkpoint, diagnostic, *, retained_folder=None):
    def api(path, data=None, token=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        body = None if data is None else json.dumps(data).encode()
        with urlopen(Request(base + path, body, headers), timeout=10) as response:
            return json.load(response)

    checkpoint('browser-player-signin')
    player = api('/api/v1/auths/signin', {'email': 'player@pilot.invalid', 'password': password})
    token = player['token']
    checkpoint('browser-folder-default')
    folder_id = retained_folder
    if folder_id is None:
        folder = api('/api/v1/folders/', {'name': 'Synthetic continuity',
                     'data': {'model_ids': ['reverie-companion']}}, token)
        if folder['data']['model_ids'] != ['reverie-companion']:
            raise RuntimeError('folder-model-not-saved')
        folder_id = folder['id']
    checkpoint('browser-player-model-inventory')
    models = api('/api/models', token=token)['data']
    diagnostic.update(
        player_ordinary_model=any(m.get('id') == 'synthetic-companion' for m in models),
        player_ordinary_name=any(m.get('id') == 'synthetic-companion'
                                 and m.get('name') == 'synthetic-companion' for m in models),
        player_reverie_model=any(m.get('id') == 'reverie-companion' for m in models),
    )

    editor_selector = '#chat-input:visible, [id^="note-chat-input-"][contenteditable="true"]:visible'

    def turn(page, prompt, date=None, *, phase):
        checkpoint(phase + '-editor')
        editor = page.locator(editor_selector)
        expect(editor).to_be_visible(timeout=18000)
        editor.fill(prompt)
        editor.press('Enter')
        if date:
            checkpoint(phase + '-date-dialog')
            dialog = page.get_by_role('dialog', name=re.compile('Story date', re.I))
            expect(dialog).to_be_visible(timeout=15000)
            dialog.get_by_role('textbox').fill(date)
            dialog.get_by_role('button', name='Confirm', exact=True).click()
        checkpoint(phase + '-completion')
        expect(page.get_by_text(re.compile(r'^Synthetic completed reply:')).filter(visible=True)).to_have_count(1, timeout=16000)
        checkpoint(phase + '-saved-route')
        page.wait_for_url(re.compile(r'/c/[^/]+$'), timeout=15000)

    checkpoint('browser-launch')
    with sync_playwright() as automation:
        browser = automation.chromium.launch()
        try:
            def open_context():
                session = browser.new_context(viewport={'width': 1200, 'height': 900}, service_workers='block')
                session.set_default_timeout(8000)
                session.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
                session.add_init_script(f'if (location.origin === {json.dumps(base)}) localStorage.setItem("token", {json.dumps(token)});')
                return session

            context = open_context()
            path = base + '/folders/' + folder_id
            checkpoint('browser-open-home')
            ordinary = context.new_page()
            ordinary.goto(base + '/', wait_until='domcontentloaded')
            expect(ordinary.locator('#chat-input')).to_be_visible(timeout=18000)
            checkpoint('browser-ordinary-picker')
            picker = ordinary.get_by_role('button', name='Selected model: synthetic-companion')
            if not picker.is_visible():
                ordinary.locator('#model-selector-model-button').click()
                checkpoint('browser-ordinary-option')
                ordinary.get_by_text('synthetic-companion', exact=True).last.click()
                checkpoint('browser-ordinary-selection')
                expect(picker).to_be_visible()
            checkpoint('browser-ordinary-turn')
            turn(ordinary, prompts['ordinary'], phase='browser-ordinary')
            ordinary.close()
            source = None
            if retained_folder is None:
                checkpoint('browser-folder-model')
                source = context.new_page()
                source.goto(path, wait_until='domcontentloaded')
                expect(source.get_by_role('button', name='Selected model: Reverie Companion')).to_be_visible(timeout=18000)
                checkpoint('browser-dated-source-turn')
                turn(source, prompts['source'], SOURCE_DATE, phase='browser-source')
                checkpoint('browser-memorize-dialog')
                source.get_by_role('button', name='Memorize through this reply', exact=True).last.press('Enter')
                dialog = source.get_by_role('dialog', name=re.compile('Memorize through this reply', re.I))
                expect(dialog).to_be_visible(timeout=12000)
                dialog.get_by_role('button', name='Confirm', exact=True).click()
                expect(dialog).not_to_be_visible()
                checkpoint('browser-published-source')
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if collect().get('chats', {}).get('source', {}).get('published'):
                        break
                    time.sleep(0.5)
                else:
                    raise RuntimeError('synthetic-source-not-published')
            checkpoint('browser-recall-page')
            if source is not None:
                context.close()
                context = open_context()
            later = context.new_page()
            checkpoint('browser-recall-navigation')
            later.goto(path, wait_until='domcontentloaded', timeout=20000)
            checkpoint('browser-recall-model')
            # The editor may render before the saved folder's model wins over
            # the ordinary chat's last selected model in a new browser session.
            expect(later.get_by_role('button', name='Selected model: Reverie Companion')).to_be_visible(timeout=18000)
            if source is not None:
                # The workspace can restore the saved source as its active tab
                # even in a fresh browser context. Focus the folder, not that chat.
                folder_tab = later.get_by_role('tablist', name='Tabs', exact=True).get_by_role(
                    'tab', name='Synthetic continuity', exact=True)
                if folder_tab.is_visible():
                    checkpoint('browser-recall-focus-folder')
                    folder_tab.click()
                    expect(folder_tab).to_have_attribute('aria-selected', 'true')
                    later.wait_for_url(path, timeout=10000)
            turn(later, prompts['later'], RECALL_DATE if retained_folder is None else UPGRADE_RECALL_DATE,
                 phase='browser-recall')
            checkpoint('browser-recall-inspector')
            later.get_by_role('button', name='What reached this reply?', exact=True).last.press('Enter')
            expect(later.get_by_role('dialog', name=re.compile('What reached this reply', re.I))).to_be_visible(timeout=12000)
            checkpoint('saved-reply-evidence')
            evidence = collect()
            return evidence
        finally:
            browser.close()
