<script lang="ts">
  import { onMount } from "svelte";
  import type { AppSettings } from "../api/types";
  import type { AppLanguage, AppLanguagePreference } from "../i18n";
  import LanguagePicker from "./LanguagePicker.svelte";

  export let settings: AppSettings;
  export let preference: AppLanguagePreference;
  export let effectiveLanguage: AppLanguage;
  export let changeLanguage: (value: AppLanguagePreference) => void;
  export let changeTheme: (value: AppSettings["theme"]) => Promise<boolean>;
  export let chooseFolder: () => Promise<void>;
  export let useDownloads: () => Promise<boolean>;
  export let finish: () => Promise<void>;

  const themes = [
    { value: "system", label: "System default" },
    { value: "light", label: "Light" },
    { value: "dark", label: "Dark" },
    { value: "oled", label: "OLED" }
  ] as const;

  let heading: HTMLHeadingElement;
  let busy = false;
  let error = "";

  onMount(() => heading.focus());

  async function apply(action: () => Promise<void | boolean>, message: string) {
    if (busy) return;
    busy = true;
    error = "";
    try {
      if (await action() === false) error = message;
    } catch {
      error = message;
    } finally {
      busy = false;
    }
  }
</script>

<main class="setup-shell">
  <section class="content-card setup-card" aria-labelledby="setup-title" aria-busy={busy}>
    <header class="setup-heading">
      <div class="brand-mark"><img src="/linkdrop_minimal_icon.svg" alt="" /></div>
      <div>
        <h1 id="setup-title" bind:this={heading} tabindex="-1">Welcome to LanDrop</h1>
        <p>Share files between your devices. Choose your language, connect, and start transferring.</p>
      </div>
    </header>

    <div class="setup-preferences">
      <fieldset>
        <legend>Appearance</legend>
        <div class="segment-control" role="group" aria-label="Appearance">
          {#each themes as theme (theme.value)}
            <button
              class:active={settings.theme === theme.value}
              class="segment-button"
              type="button"
              aria-pressed={settings.theme === theme.value}
              disabled={busy}
              on:click={() => apply(() => changeTheme(theme.value), "Unable to change the theme.")}
            >{theme.label}</button>
          {/each}
        </div>
      </fieldset>
      <LanguagePicker {preference} {effectiveLanguage} {changeLanguage} />
    </div>

    <section class="setup-folder" aria-labelledby="setup-folder-title">
      <h2 id="setup-folder-title">Choose a save folder</h2>
      <p data-i18n-skip={settings.defaultReceiveFolder ? "" : undefined}>
        {settings.defaultReceiveFolder ?? "Ask every time"}
      </p>
      <div class="inline-actions">
        <button class="soft-button" type="button" disabled={busy}
          on:click={() => apply(useDownloads, "Default receive folder was not changed.")}>
          Downloads/LanDrop
        </button>
        <button class="soft-button" type="button" disabled={busy}
          on:click={() => apply(chooseFolder, "Default receive folder was not changed.")}>
          Choose another folder
        </button>
      </div>
    </section>

    {#if error}<p class="setup-error" role="alert">{error}</p>{/if}
    <footer>
      <button class="primary-button" type="button" disabled={busy}
        on:click={() => apply(finish, "Unable to finish setup.")}>
        Finish setup
      </button>
    </footer>
  </section>
</main>

<style>
  .setup-shell {
    min-height: 100dvh;
    display: grid;
    place-items: center;
    padding: clamp(18px, 5vw, 56px);
  }

  .setup-card {
    width: min(100%, 610px);
    padding: clamp(20px, 5vw, 36px);
    display: grid;
    gap: 24px;
  }

  .setup-heading {
    display: flex;
    align-items: flex-start;
    gap: 16px;
  }

  .setup-heading .brand-mark { flex: 0 0 auto; }
  .setup-heading h1 { margin: 0; line-height: 1.15; font-size: clamp(1.65rem, 5vw, 2.25rem); }
  .setup-heading h1:focus { outline: none; }
  .setup-heading p { margin: 8px 0 0; color: var(--muted); }
  .setup-preferences { display: grid; gap: 16px; }
  fieldset { margin: 0; padding: 0; border: 0; min-inline-size: 0; }
  legend { margin-block-end: 8px; padding: 0; font-weight: 650; }
  .setup-preferences .segment-control { flex-wrap: wrap; }

  .setup-folder {
    min-width: 0;
    padding: 16px;
    border: 1px solid var(--border);
    border-radius: 16px;
    background: var(--panel-raised);
  }

  .setup-folder h2 { margin: 0; font-size: 1rem; }
  .setup-folder p { margin: 4px 0 12px; color: var(--muted); overflow-wrap: anywhere; }
  .setup-error { margin: 0; color: var(--danger); }
  footer { display: flex; justify-content: flex-end; }
</style>
