"""Local browser checks for multicolor background controls; no fitting jobs."""
from pathlib import Path
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright
import base64
import io
import json
import time
import traceback
import argparse
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--url', default='http://127.0.0.1:8765/profile.html', help='Local workbench page URL')
parser.add_argument('--out', type=Path, default=Path(tempfile.gettempdir())/'glyphflow-background-browser-qa', help='Fixture, screenshots and JSON report directory')
parser.add_argument('--browser-executable', help='Use an existing Chromium/Chrome executable instead of the Playwright browser')
parser.add_argument('--chips-only', action='store_true', help='Only check deselecting a color chip in multiple and automatic edge modes')
args = parser.parse_args()
URL = args.url
OUT = args.out.expanduser().resolve()
OUT.mkdir(parents=True, exist_ok=True)
W, H = 1803, 800
LEFT, RIGHT, SUBJECT, RAW = '#123456', '#c8b397', '#297a5e', '#415c83'
fixture = Image.new('RGBA', (W, H), LEFT)
draw = ImageDraw.Draw(fixture)
draw.rectangle((900, 0, W-1, H-1), fill=RIGHT)
draw.rectangle((650, 220, 1150, 620), fill=SUBJECT)
draw.rectangle((775, 325, 875, 425), fill=LEFT)
draw.rectangle((980, 350, 1060, 430), fill=RAW)
fixture_path = OUT / 'two-backgrounds-and-island.png'
fixture.save(fixture_path)

checks = []
errors = []

def check(condition, label, details=None):
    item = {'name': label, 'pass': bool(condition)}
    if details is not None: item['details'] = details
    checks.append(item)
    print(json.dumps(item, ensure_ascii=False), flush=True)


def capture(page):
    return page.evaluate('window.PjskRollerBridge.getRenderedInput()')


def project(page):
    return page.evaluate('window.PjskRollerBridge.captureProject()')


def editor(page):
    return page.evaluate('window.PjskRollerBridge.captureProject().editorState')


def pixels(value):
    return Image.open(io.BytesIO(base64.b64decode(value['imageData'].split(',', 1)[1]))).convert('RGBA')


def add_color(page, color):
    page.locator('#bgManualColor').evaluate('''(node, color) => {
      node.value = color;
      node.dispatchEvent(new Event('input', { bubbles:true }));
      node.dispatchEvent(new Event('change', { bubbles:true }));
    }''', color)
    page.locator('#bgAddColor').click()


def change_range(page, selector, value):
    page.locator(selector).evaluate('''(node, value) => {
      node.value = String(value);
      node.dispatchEvent(new Event('input', { bubbles:true }));
      node.dispatchEvent(new Event('change', { bubbles:true }));
    }''', value)


def import_project(page, value, name):
    page.locator('#wbImportProject').set_input_files({'name': name, 'mimeType': 'application/json', 'buffer': json.dumps(value, ensure_ascii=False).encode()})
    page.wait_for_function('''(expected) => {
      const state = window.PjskRollerBridge.captureProject().editorState;
      return state.bgSeedSource === expected.source && JSON.stringify(state.bgColors) === JSON.stringify(expected.colors);
    }''', arg={'source': value['editorState'].get('bgSeedSource', 'multiple'), 'colors': value['editorState'].get('bgColors', [value['editorState']['foregroundOptions']['seedColor'].lower()])})


def clean_alpha_check(page, label, left, right):
    current = pixels(capture(page))
    check(current.size == (W, H), label + ': native canvas dimensions')
    sample = {'left': current.getpixel((100, 100))[3], 'right': current.getpixel((1600, 100))[3], 'island': current.getpixel((825, 375))[3], 'subject': current.getpixel((700, 500))[3]}
    check(sample == {'left':left, 'right':right, 'island':255, 'subject':255}, label + ': actual PNG alpha and closed island', sample)
    return current


def check_chip_controls(page):
    page.locator('#bgSeedSource').select_option('multiple')
    page.locator('#bgClearColors').click()
    add_color(page, LEFT)
    add_color(page, RIGHT)
    page.locator('#bgSeedPalette').get_by_role('button', name=f'移除背景色 {LEFT.upper()}', exact=True).click()
    state = editor(page)
    check(state['bgSeedSource'] == 'multiple' and state['bgColors'] == [RIGHT], 'deselecting one manual chip retains only the other color', state['bgColors'])
    clean_alpha_check(page, 'manual chip deselected', 255, 0)

    page.locator('#bgSeedSource').select_option('edge')
    page.locator('#bgSeedPalette').get_by_role('button', name=f'移除背景色 {LEFT.upper()}', exact=True).click()
    state = editor(page)
    check(state['bgSeedSource'] == 'multiple', 'deselecting automatic edge chip switches to multiple source')
    check(state['bgColors'] == [RIGHT], 'deselecting automatic edge chip preserves remaining sampled color', state['bgColors'])
    clean_alpha_check(page, 'automatic edge chip deselected', 255, 0)

with sync_playwright() as p:
    browser = p.chromium.launch(**({'executable_path':args.browser_executable} if args.browser_executable else {}))
    page = browser.new_page(viewport={'width':1366, 'height':900}, device_scale_factor=1)
    page.set_default_timeout(10000)
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        response = page.goto(URL)
        check(response.status == 200, 'workbench served')
        page.wait_for_function('window.PjskRollerBridge && window.GlyphFlowBackground')
        page.locator('#fileInput').set_input_files(str(fixture_path))
        page.wait_for_function('window.PjskRollerBridge.getViewSummary().hasImage')
        page.locator('[data-wb-panel="reference"]').click()
        page.locator('[data-view="original"]').click()
        page.locator('[data-grid="0"]').click()
        page.locator('#guidesToggle').uncheck()
        page.locator('#bgSimplify').check()
        page.locator('#bgSeedSource').select_option('multiple')
        change_range(page, '#bgTolerance', 0)
        page.locator('#bgClearColors').click()
        if args.chips_only:
            check_chip_controls(page)
        else:
            clean_alpha_check(page, 'empty selection', 255, 255)
            check(editor(page)['bgSeedSource'] == 'multiple' and editor(page)['bgColors'] == [], 'clear preserves explicit empty selection')

            add_color(page, LEFT)
            check(editor(page)['bgColors'] == [LEFT], 'first manual raw color added')
            clean_alpha_check(page, 'one selected background', 0, 255)
            add_color(page, RIGHT)
            check(editor(page)['bgColors'] == [LEFT, RIGHT], 'multiple manual colors retained')
            clean_alpha_check(page, 'both selected backgrounds', 0, 0)
            add_color(page, LEFT)
            check(editor(page)['bgColors'] == [LEFT, RIGHT], 'duplicate manual color deduplicated')

            before = capture(page)
            before_canvas = page.locator('#preview').evaluate('(node)=>node.toDataURL("image/png")')
            page.locator('#bgShowRemoval').check()
            after = capture(page)
            after_canvas = page.locator('#preview').evaluate('(node)=>node.toDataURL("image/png")')
            check(before['imageData'] == after['imageData'] and before['revision'] == after['revision'], 'removal diagnostic excluded from clean capture and revision')
            check(before_canvas != after_canvas, 'removal diagnostic visibly changes preview canvas')
            old_bg = page.locator('#bgColorSelect').input_value()
            next_bg = page.locator('#bgColorSelect option').evaluate_all('(nodes)=>nodes.map(n=>n.value)').copy()
            next_bg = next(value for value in next_bg if value != old_bg)
            page.locator('#bgColorSelect').select_option(next_bg)
            tint_after = capture(page)
            check(tint_after['imageData'] == after['imageData'] and tint_after['revision'] == after['revision'], 'preview tint excluded from clean capture and revision')
            saved = project(page)
            check(saved['editorState']['bgColors'] == [LEFT, RIGHT] and saved['editorState']['bgSeedSource'] == 'multiple' and saved['editorState']['bgShowRemoval'] is True, 'project stores selected array, source and preview preference')

            page.locator('#bgClearColors').click()
            clean_alpha_check(page, 'clear after multiple colors', 255, 255)
            page.locator('#bgSampleEdges').click()
            edge_state = editor(page)
            check(set(edge_state['bgColors']) == {LEFT, RIGHT} and edge_state['bgSeedSource'] == 'multiple', 'join edges uses raw eight samples and activates multiple source', edge_state['bgColors'])
            clean_alpha_check(page, 'joined edges', 0, 0)
            page.locator('#bgSeedSource').select_option('edge')
            clean_alpha_check(page, 'automatic edge source', 0, 0)

            page.locator('#bgSeedSource').select_option('multiple')
            page.locator('#bgClearColors').click()
            page.locator('#bgPaletteSuggestions').evaluate('(node)=>node.closest("details").open=true')
            suggestions = page.locator('#bgPaletteSuggestions button')
            check(suggestions.count() == 33, '33 palette suggestions rendered')
            palette_button = suggestions.nth(17)
            palette_button.click()
            palette_color = editor(page)['bgColors']
            check(len(palette_color) == 1 and palette_button.get_attribute('aria-pressed') == 'true', 'palette button toggles selected color on')
            palette_button.click()
            check(editor(page)['bgColors'] == [] and palette_button.get_attribute('aria-pressed') == 'false', 'palette button toggles selected color off')

            page.locator('#bgShowRemoval').uncheck()
            page.locator('[data-view="mapped"]').click()
            page.locator('#bgPickColor').click()
            bbox = page.locator('#preview').bounding_box()
            page.locator('#preview').click(position={'x':bbox['width']*1010/W, 'y':bbox['height']*390/H})
            picked = editor(page)['bgColors']
            check(picked == [RAW], 'mapped-view picker reads original raw RGB, not 33-color result', picked)
            page.keyboard.press('Escape')
            check(page.locator('#bgPickColor').get_attribute('aria-pressed') == 'false', 'Escape ends continuous background picker')

            # Exercise the actual project JSON import control, including validation.
            import_project(page, saved, 'multicolor-background-project.json')
            restored = editor(page)
            check(restored['bgColors'] == [LEFT, RIGHT] and restored['bgSeedSource'] == 'multiple' and restored['bgShowRemoval'] is True, 'JSON import restores array, source and diagnostic preference')
            clean_alpha_check(page, 'restored multiple colors', 0, 0)
            check(page.locator('#bgSeedSource').input_value() == 'multiple' and page.locator('#bgShowRemoval').is_checked(), 'restored background controls reflect project state')

            legacy = json.loads(json.dumps(saved))
            for key in ('bgSeedSource','bgColors','bgShowRemoval'): legacy['editorState'].pop(key, None)
            legacy['editorState']['foregroundOptions'] = {'seedMode':'color','seedColor':LEFT.upper(),'cropForeground':False}
            import_project(page, legacy, 'legacy-single-color-project.json')
            migrated = editor(page)
            check(migrated['bgColors'] == [LEFT] and migrated['bgSeedSource'] == 'multiple', 'legacy single color migrates to canonical array', migrated['bgColors'])
            clean_alpha_check(page, 'migrated single color', 0, 255)

            check_chip_controls(page)

            page.set_viewport_size({'width':320, 'height':740})
            page.locator('[data-wb-panel="reference"]').click()
            page.locator('#bgPaletteSuggestions').evaluate('(node)=>node.closest("details").open=true')
            for button in page.locator('#bgPaletteSuggestions button').all():
                if button.get_attribute('aria-pressed') != 'true': button.click()
            overflow = page.evaluate('''() => ({
              width:innerWidth, document:document.documentElement.scrollWidth,
              regions:[...document.querySelectorAll('.wb-controls,.wb-panel-scroll,#bgColorRow,#bgSeedPalette,#bgPaletteSuggestions')]
                .filter(node=>node.getClientRects().length).map(node=>({id:node.id||node.className,client:node.clientWidth,scroll:node.scrollWidth}))
            })''')
            check(overflow['document'] <= overflow['width'] + 1 and all(region['scroll'] <= region['client'] + 1 for region in overflow['regions']), '320px viewport with 33+ selected chips has no horizontal overflow', overflow)
            label_overflow = page.locator('#bgPaletteSuggestions button').evaluate_all('''(buttons) => buttons.flatMap(button => {
              const style = getComputedStyle(button), box = button.getBoundingClientRect();
              if (parseFloat(style.fontSize) === 0 || style.overflow !== 'visible') return [];
              const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT), problems = [];
              while (walker.nextNode()) {
                const node = walker.currentNode, element = node.parentElement;
                if (!node.textContent.trim() || element.closest('.sr-only,[hidden]')) continue;
                const textStyle = getComputedStyle(element);
                if (textStyle.visibility === 'hidden' || textStyle.display === 'none' || parseFloat(textStyle.fontSize) === 0) continue;
                const range = document.createRange(); range.selectNodeContents(node);
                if ([...range.getClientRects()].some(rect=>rect.bottom>box.bottom+1 || rect.top<box.top-1 || rect.left<box.left-1 || rect.right>box.right+1)) problems.push(node.textContent.trim());
              }
              return problems;
            })''')
            check(not label_overflow, 'palette text remains inside its color button', label_overflow[:5])
            page.screenshot(path=str(OUT/'mobile-320.png'), full_page=True)
            page.set_viewport_size({'width':1366, 'height':900})
            page.screenshot(path=str(OUT/'desktop.png'), full_page=True)
        check(not errors, 'no browser page errors', errors)
    except Exception as error:
        checks.append({'name':'uncaught UI QA exception','pass':False,'details':str(error)})
        traceback.print_exc()
        try: page.screenshot(path=str(OUT/'failure.png'), full_page=True)
        except Exception: pass
    finally:
        browser.close()
        report = {'passed':sum(item['pass'] for item in checks),'total':len(checks),'checks':checks,'pageErrors':errors,'artifacts':str(OUT)}
        (OUT/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2))
if any(not item['pass'] for item in checks): raise SystemExit(1)
