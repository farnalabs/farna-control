<template>
  <button
    ref="triggerRef"
    v-bind="attrs"
    type="button"
    :aria-haspopup="props.ariaHaspopup"
    :aria-expanded="open ? 'true' : 'false'"
    :aria-controls="resolvedControls"
    :disabled="disabled"
    @click="onTriggerClick"
    @keydown="onTriggerKeydown"
  >
    <slot name="trigger" :open="open" />
  </button>
  <div
    v-if="open"
    ref="panelRef"
    :id="ownPanelId"
    :class="panelClass"
    :style="resolvedPanelStyle"
    :role="panelRole === 'none' ? undefined : panelRole"
    :aria-label="panelLabel"
    :data-testid="panelTestid"
    @keydown="onPanelKeydown"
    @click="onPanelClick"
  >
    <slot name="panel" :open="open" :close="close" :trigger-el="triggerRef" />
  </div>
</template>

<script lang="ts">
let menuCounter = 0

export function nextMenuId(): string {
  menuCounter += 1
  return `menu-button-panel-${menuCounter}`
}
</script>

<script setup lang="ts">
/**
 * The ONE shared popover-menu trigger (FAR-2913).
 *
 * Non-modal by design: it renders a real `<button>` trigger carrying
 * `aria-haspopup` / `aria-expanded` / `aria-controls`, plus the panel while
 * open. Focus is never trapped — Tab leaves the panel — and two slots let a
 * caller keep its existing trigger content and panel markup:
 *
 *   - `trigger` renders inside the button;
 *   - `panel` renders inside the popover region, scoped with `close`,
 *     `open` and `triggerEl` (for a panel that teleports or measures itself).
 *
 * The open state is controlled (`open` in, `update:open` out) so a site keeps
 * its own side effects (loading a payload on open, clearing a selection).
 *
 * Keyboard contract (WAI-ARIA menu-button): Enter/Space/ArrowDown on the
 * trigger opens it; ArrowDown/ArrowUp/Home/End move between `role="menuitem"`
 * rows in the panel; Escape closes it and returns focus to the trigger. Escape
 * is handled on both the trigger and the panel, so it works whether focus is
 * still on the trigger or has moved into the panel.
 *
 * Attribute fall-through: `class` and every other attribute (`data-testid`,
 * `aria-label`, listeners) land on the trigger button. The panel
 * is configured with explicit props (`panelClass`, `panelStyle`, `panelTestid`,
 * `panelLabel`, `panelRole`, `panelId`) because a fragment has no single root to
 * inherit them.
 *
 * `closeOnOutsideClick` is on by default; a site that already owns dismiss
 * handling across a teleported panel (NotificationBell) turns it off.
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useAttrs, watch } from 'vue'

defineOptions({ name: 'UiMenuButton', inheritAttrs: false })

const props = withDefaults(defineProps<{
  /** Controlled open state. */
  open?: boolean
  disabled?: boolean
  /** `aria-haspopup` value; `menu` for a menu panel, `dialog` for a dialog-shaped one. */
  ariaHaspopup?: 'menu' | 'dialog' | 'listbox' | 'tree' | 'grid' | 'true'
  /** Explicit id of the panel the trigger controls (default: generated). */
  controls?: string
  /** The panel element's own id (default: the same generated id as `controls`). */
  panelId?: string
  /** Panel wrapper classes (positioning, width, surface). */
  panelClass?: string
  /** Panel wrapper inline style (a teleported/collapsed panel may need none). */
  panelStyle?: Record<string, string>
  /** `anchored` pins the panel to the trigger with `position: fixed` (escapes an overflow-clipped table). */
  panelPlacement?: 'static' | 'anchored'
  panelTestid?: string
  panelLabel?: string
  /** Panel role; `none` omits the attribute (a panel that renders elsewhere). */
  panelRole?: 'menu' | 'dialog' | 'listbox' | 'tree' | 'grid' | 'none'
  /** Close when a click lands outside the trigger and panel. */
  closeOnOutsideClick?: boolean
  /** Return focus to the trigger when Escape closes the panel. */
  restoreFocusOnClose?: boolean
  /** Clicking the trigger toggles it (set false for an always-open-on-click chip). */
  toggleOnClick?: boolean
  /** Stop the trigger's click/keydown from bubbling (a trigger inside a clickable row). */
  stopPropagation?: boolean
  /** Move focus to the first menu item when the panel opens. */
  focusFirstItemOnOpen?: boolean
}>(), {
  open: false,
  disabled: false,
  ariaHaspopup: 'menu',
  panelRole: 'menu',
  panelPlacement: 'static',
  closeOnOutsideClick: true,
  restoreFocusOnClose: true,
  toggleOnClick: true,
  stopPropagation: false,
  focusFirstItemOnOpen: true,
})

const emit = defineEmits<{ (e: 'update:open', value: boolean): void }>()

const generatedId = nextMenuId()
const resolvedControls = computed(() => props.controls || props.panelId || generatedId)
const ownPanelId = computed(() => props.panelId || (props.controls ? undefined : generatedId))

const attrs = useAttrs()
const triggerRef = ref<HTMLButtonElement | null>(null)
const panelRef = ref<HTMLElement | null>(null)
/** Width used to right-align an anchored panel (the panel sets `w-44`). */
const ANCHORED_PANEL_WIDTH = 176
const anchoredStyle = ref<Record<string, string> | undefined>(undefined)
const resolvedPanelStyle = computed(() => props.panelStyle ?? (props.panelPlacement === 'anchored' ? anchoredStyle.value : undefined))

/** Set when the CURRENT close should return focus to the trigger (Escape only). */
let restoreFocusPending = false

function computeAnchoredPosition(): void {
  const trigger = triggerRef.value
  if (!trigger) return
  const rect = trigger.getBoundingClientRect()
  const gutter = 8
  const left = Math.min(
    Math.max(gutter, rect.right - ANCHORED_PANEL_WIDTH),
    Math.max(gutter, window.innerWidth - ANCHORED_PANEL_WIDTH - gutter),
  )
  anchoredStyle.value = {
    position: 'fixed',
    top: `${rect.bottom + 4}px`,
    left: `${left}px`,
  }
}

function menuItems(): HTMLElement[] {
  return Array.from(panelRef.value?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])
    .filter((item) => !item.hasAttribute('disabled') && item.getAttribute('aria-disabled') !== 'true')
}

function focusItem(index: number): void {
  const items = menuItems()
  if (!items.length) return
  const bounded = (index + items.length) % items.length
  items[bounded]?.focus()
}

function close(restoreFocus = false): void {
  restoreFocusPending = restoreFocus
  emit('update:open', false)
}

function openPanel(): void {
  emit('update:open', true)
}

function onTriggerClick(event: MouseEvent): void {
  if (props.stopPropagation) event.stopPropagation()
  if (props.disabled) return
  if (props.toggleOnClick && props.open) close(false)
  else openPanel()
}

function onTriggerKeydown(event: KeyboardEvent): void {
  if (props.stopPropagation) event.stopPropagation()
  if (props.disabled) return
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    if (props.toggleOnClick && props.open) close(false)
    else openPanel()
  } else if (event.key === 'ArrowDown') {
    event.preventDefault()
    if (!props.open) openPanel()
    else focusItem(0)
  } else if (event.key === 'Escape' && props.open) {
    event.preventDefault()
    close(props.restoreFocusOnClose)
  }
}

function onPanelKeydown(event: KeyboardEvent): void {
  // The panel owns its keys: they must not reach a clickable row the trigger
  // sits in (Enter on a row opens the row). Default behaviour is untouched.
  event.stopPropagation()
  if (event.key === 'Escape') {
    event.preventDefault()
    close(props.restoreFocusOnClose)
    return
  }
  const items = menuItems()
  if (!items.length) return
  const current = items.indexOf(document.activeElement as HTMLElement)
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    focusItem(current < 0 ? 0 : current + 1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    focusItem(current < 0 ? items.length - 1 : current - 1)
  } else if (event.key === 'Home') {
    event.preventDefault()
    focusItem(0)
  } else if (event.key === 'End') {
    event.preventDefault()
    focusItem(items.length - 1)
  }
}

function onPanelClick(event: MouseEvent): void {
  if (props.stopPropagation) event.stopPropagation()
}

function onDocumentClick(event: MouseEvent): void {
  if (!props.closeOnOutsideClick || !props.open) return
  const target = event.target as Node | null
  if (!target) return
  if (triggerRef.value?.contains(target)) return
  if (panelRef.value?.contains(target)) return
  // A teleported panel is outside this subtree but still owns its own DOM id.
  const controlledPanel = props.controls ? document.getElementById(props.controls) : null
  if (controlledPanel?.contains(target)) return
  close(false)
}

function onOpenChange(open: boolean, wasOpen: boolean | undefined): void {
  if (open) {
    if (props.panelPlacement === 'anchored') {
      computeAnchoredPosition()
      window.addEventListener('resize', computeAnchoredPosition)
      document.addEventListener('scroll', computeAnchoredPosition, true)
    }
    if (props.focusFirstItemOnOpen) nextTick(() => focusItem(0))
    return
  }
  window.removeEventListener('resize', computeAnchoredPosition)
  document.removeEventListener('scroll', computeAnchoredPosition, true)
  if (wasOpen && restoreFocusPending) triggerRef.value?.focus()
  restoreFocusPending = false
}

watch(() => props.open, onOpenChange)

onMounted(() => {
  // A controlled menu can be mounted already open; the watcher never fires for
  // that first value, so run the open side effects once here.
  if (props.open) onOpenChange(true, false)
  if (props.closeOnOutsideClick) document.addEventListener('click', onDocumentClick)
})
onBeforeUnmount(() => {
  document.removeEventListener('click', onDocumentClick)
  window.removeEventListener('resize', computeAnchoredPosition)
  document.removeEventListener('scroll', computeAnchoredPosition, true)
})

defineExpose({ triggerEl: triggerRef, panelEl: panelRef, focusTrigger: () => triggerRef.value?.focus() })
</script>
