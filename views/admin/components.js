const { computed } = window.Vue;

const icons = [
  "M3 5a2 2 0 0 1 2-2h6l10 10-8 8L3 11zm4 1a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3",
  "M3 4h18a2 2 0 0 1 2 2v4a2 2 0 0 0 0 4v4a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2v-4a2 2 0 0 0 0-4V6a2 2 0 0 1 2-2m7 4v8h2V8zm5 0v8h2V8z",
  "M12 2a5 5 0 1 1 0 10 5 5 0 0 1 0-10M3 22v-3a7 7 0 0 1 7-5h4a7 7 0 0 1 7 5v3z",
];
export const pageTabs = ["模型定价", "充值卡密", "用户与记录"].map((label, index) => ({
  label,
  icon: icons[index],
}));

export const UiSegments = {
  props: { items: Array, selected: String, disabled: Boolean, label: String },
  emits: ["select"],
  setup(props, { emit }) {
    const index = computed(() => Math.max(0, props.items.findIndex((item) => item.value === props.selected)));
    const choose = (next) => {
      if (!props.disabled && next !== index.value) emit("select", props.items[next].value);
    };
    const onKey = (event) => {
      if (props.disabled || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const current = Number(event.target.closest("button")?.dataset.index);
      if (!Number.isInteger(current)) return;
      event.preventDefault();
      const last = props.items.length - 1;
      const next =
        event.key === "Home"
          ? 0
          : event.key === "End"
            ? last
            : Math.max(0, Math.min(last, current + (event.key === "ArrowRight" ? 1 : -1)));
      choose(next);
      event.currentTarget.querySelectorAll("button")[next]?.focus();
    };
    return { index, choose, onKey };
  },
  template: `
    <div class="ui-segments" role="group" :aria-label="label" @keydown="onKey">
      <button
        v-for="(item, position) in items"
        :key="item.value"
        type="button"
        :data-index="position"
        :class="{active: index === position}"
        :disabled="disabled"
        :aria-pressed="index === position"
        @click="choose(position)"
      >{{ item.label }}</button>
    </div>`,
};

export const UiRing = {
  props: { value: Number },
  template: `
    <div class="ui-ring" :style="{'--ring-value': value}" role="img" :aria-label="'有效及已兑换卡密中，已兑换 ' + value + '%'">
      <strong>{{ value }}%</strong>
    </div>`,
};

export const UiToggle = {
  props: { value: Boolean, disabled: Boolean, label: String },
  emits: ["select"],
  template: `
    <label class="ui-toggle">
      <input type="checkbox" role="switch" :checked="value" :disabled="disabled" :aria-label="label" @change="$emit('select', $event.target.checked)" />
    </label>`,
};

export const UiButton = {
  props: { label: String, disabled: Boolean, danger: Boolean, variant: String },
  emits: ["activate"],
  template: `
    <div class="ui-button" :class="[{danger}, variant ? 'variant-' + variant : '']">
      <button type="button" :disabled="disabled" @click="$emit('activate')">{{ label }}</button>
    </div>`,
};

export const UiSlider = {
  props: { value: Number },
  emits: ["select"],
  template: `
    <div class="ui-slider">
      <input type="range" min="1" max="100" :value="value" aria-label="生成卡密数量" @input="$emit('select', Number($event.target.value))" />
    </div>`,
};

export const UiDialog = {
  components: { UiButton },
  props: { title: String, body: String, disabled: Boolean },
  emits: ["confirm", "cancel"],
  template: `
    <div class="confirmation-content">
      <p class="confirmation-copy">{{ body }}</p>
      <div class="confirmation-actions">
        <ui-button label="取消" variant="text" :disabled="disabled" @activate="$emit('cancel')"></ui-button>
        <ui-button label="确认" :disabled="disabled" @activate="$emit('confirm')"></ui-button>
      </div>
    </div>`,
};
