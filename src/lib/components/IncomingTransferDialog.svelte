<script lang="ts">
  import { createEventDispatcher } from "svelte";
  import type { IncomingTransferOffer } from "../api/types";
  import { formatBytes } from "../utils/format";

  export let offer: Pick<IncomingTransferOffer, "senderName" | "fileCount" | "directoryCount" | "totalBytes" | "topLevelItems">;
  export let busy = false;
  export let verificationCode = "";
  export let error = "";

  const dispatch = createEventDispatcher<{ accept: void; reject: void }>();

  $: previewItems = offer.topLevelItems.slice(0, 8);
  $: hiddenItemCount = Math.max(offer.topLevelItems.length - previewItems.length, 0);
</script>

<div class="modal-backdrop">
  <section class="modal-card incoming-offer-card">
    <span class="mini-pill accent">{verificationCode ? "Quick Share" : "Incoming transfer"}</span>
    <h3>{offer.senderName}</h3>
    <p>
      Wants to send {offer.fileCount} files
      {#if offer.directoryCount > 0}
        across {offer.directoryCount} folders
      {/if}
      for a total of {formatBytes(offer.totalBytes)}.
    </p>

    {#if verificationCode}
      <p>Match this code on the sending device before accepting. <strong>{verificationCode}</strong></p>
    {/if}
    <details class="offer-items-menu" open={Boolean(verificationCode)}>
      <summary>
        <span>Selected items</span>
        <span>{offer.topLevelItems.length} item{offer.topLevelItems.length === 1 ? "" : "s"}</span>
      </summary>

      <div class="preview-list offer-items-list">
        {#each previewItems as item}
          <div class="preview-row">
            <span title={item.name}>{item.name}</span>
            <span>
              {item.kind}
              {#if item.size}
                | {formatBytes(item.size)}
              {/if}
            </span>
          </div>
        {/each}

        {#if hiddenItemCount > 0}
          <div class="small-note">+{hiddenItemCount} more item{hiddenItemCount === 1 ? "" : "s"} in this transfer.</div>
        {/if}
      </div>
    </details>

    {#if error}<p role="alert">{error}</p>{/if}
    <div class="inline-actions">
      <button class="primary-button" disabled={busy} on:click={() => dispatch("accept")}>
        {busy ? "Working..." : "Accept"}
      </button>
      <button class="soft-button" disabled={busy} on:click={() => dispatch("reject")}>
        Reject
      </button>
    </div>
  </section>
</div>
