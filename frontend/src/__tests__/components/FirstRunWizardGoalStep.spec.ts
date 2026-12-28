import { afterEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import FirstRunWizardGoalStep from '../../components/onboarding/FirstRunWizardGoalStep.vue'

const allGoals = ['find_bug', 'review_pr', 'deliver_ticket'] as const

function mountStep(props: Record<string, unknown> = {}) {
  return mount(FirstRunWizardGoalStep, {
    attachTo: document.body,
    props: {
      runnableGoals: [...allGoals],
      recommendedGoal: 'find_bug',
      ...props,
    },
  })
}

afterEach(() => {
  document.body.innerHTML = ''
})

describe('FirstRunWizardGoalStep', () => {
  it('renders the outcome choice with equal native radio cards and the recommended text', () => {
    const wrapper = mountStep()

    expect(wrapper.get('[data-testid="first-run-wizard-goal-heading"]').text()).toBe('What shall we do first?')
    expect(wrapper.get('[data-testid="first-run-wizard-goal-rule"]').text()).toContain('never merges it automatically')
    expect(wrapper.findAll('input[type="radio"]')).toHaveLength(3)
    expect((wrapper.get('[data-testid="first-run-wizard-goal-find_bug"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.get('[data-testid="first-run-wizard-goal-find_bug"]').element.parentElement?.textContent).toContain('Recommended')
    expect(wrapper.findAll('[data-testid="first-run-wizard-goal-options"] input[type="radio"]')).toHaveLength(3)
    const bodyText = wrapper.text()
    expect(bodyText).toContain('Inspect this codebase for one actionable defect')
    expect(bodyText).toContain('Requires a connected source and a ready runner.')
    expect(bodyText).toContain('Review a pull request against its code, checks and stated intent')
    expect(bodyText).toContain('Take a ticket or task description')
  })

  it('omits the recommended text when no source and runner are runnable', () => {
    const wrapper = mountStep({ recommendedGoal: null })

    expect(wrapper.text()).not.toContain('Recommended')
  })

  it('hides unavailable goals and explains why they are not shown', () => {
    const wrapper = mountStep({ runnableGoals: ['find_bug'] })

    expect(wrapper.findAll('input[type="radio"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="first-run-wizard-goal-review_pr"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="first-run-wizard-goal-hidden-reason"]').text()).toContain('hidden')
  })

  it('pre-selects the first runnable card when Find a bug is unavailable', () => {
    const wrapper = mountStep({ runnableGoals: ['review_pr', 'deliver_ticket'], recommendedGoal: null })

    expect((wrapper.get('[data-testid="first-run-wizard-goal-review_pr"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-goal-find_bug"]').exists()).toBe(false)
  })

  it('shows a plain unavailable state without a dead-end card', async () => {
    const wrapper = mountStep({ runnableGoals: [] })

    expect(wrapper.findAll('input[type="radio"]')).toHaveLength(0)
    expect(wrapper.get('[data-testid="first-run-wizard-goal-unavailable"]').text()).toContain('No onboarding job')
    const button = wrapper.get('[data-testid="first-run-wizard-goal-continue"]')
    expect(button.attributes('disabled')).toBeDefined()
    expect(button.classes()).toContain('min-h-11')
    button.element.removeAttribute('disabled')
    await button.trigger('click')
    expect(wrapper.emitted('continue')).toBeUndefined()
  })

  it('re-selects a runnable goal when the available goals change', async () => {
    const wrapper = mountStep({ runnableGoals: ['find_bug'] })

    await wrapper.setProps({ runnableGoals: ['review_pr', 'deliver_ticket'] })
    expect((wrapper.get('[data-testid="first-run-wizard-goal-review_pr"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-goal-find_bug"]').exists()).toBe(false)
  })

  it('selects the first runnable goal when goals become available later', async () => {
    const wrapper = mountStep({ runnableGoals: [] })

    await wrapper.setProps({ runnableGoals: ['review_pr'] })
    expect((wrapper.get('[data-testid="first-run-wizard-goal-review_pr"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-goal-unavailable"]').exists()).toBe(false)
  })

  it('restores a runnable initial goal when it changes in flow state', async () => {
    const wrapper = mountStep({ runnableGoals: ['find_bug', 'deliver_ticket'] })

    await wrapper.setProps({ initialGoal: 'deliver_ticket' })
    expect((wrapper.get('[data-testid="first-run-wizard-goal-deliver_ticket"]').element as HTMLInputElement).checked).toBe(true)
  })

  it('selects with native keyboard radio navigation and emits the selected goal', async () => {
    const wrapper = mountStep({ runnableGoals: ['find_bug', 'review_pr'] })
    const radios = wrapper.findAll('input[type="radio"]')

    expect(radios.map(radio => radio.attributes('type'))).toEqual(['radio', 'radio'])
    expect(radios[0].attributes('name')).toBeTruthy()
    expect(radios[0].attributes('name')).toBe(radios[1].attributes('name'))
    expect(radios[0].element.parentElement?.tagName).toBe('LABEL')

    await radios[1].setValue(true)
    await wrapper.get('[data-testid="first-run-wizard-goal-continue"]').trigger('click')

    expect((radios[1].element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.emitted('continue')).toEqual([['review_pr']])
  })

  it('restores a still-runnable stored goal and focuses the heading', async () => {
    const wrapper = mountStep({ initialGoal: 'deliver_ticket', runnableGoals: ['find_bug', 'deliver_ticket'] })
    await flushPromises()
    await nextTick()

    expect((wrapper.get('[data-testid="first-run-wizard-goal-deliver_ticket"]').element as HTMLInputElement).checked).toBe(true)
    expect(document.activeElement).toBe(wrapper.get('[data-testid="first-run-wizard-goal-heading"]').element)
  })
})
