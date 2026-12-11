<!--
	GOV.UK notification banner (neutral, blue) shown on every page in the public demo.
	It is the first full-width band of the page, above the header (John, 2026-12-11: the notice right at the top),
	not a block before each page's h1 as GOV.UK places it, because /chat is a fixed-height full-bleed page: a banner
	inside the scrolling content would push its input below the fold. The layout counts its height in
	--header-height. No "Important" title row (John, 2026-12-11: the notice is plainly important), so the region
	takes its name from aria-label instead.
-->
<div
	id="public-demo-banner"
	class="govuk-notification-banner"
	role="region"
	aria-label="Public demo notice"
>
	<div class="govuk-notification-banner__content">
		<p class="govuk-notification-banner__heading">
			This is a public demo. It shows documentation from public GitHub repositories only.
		</p>
	</div>
</div>

<style>
	.govuk-notification-banner {
		flex-shrink: 0;
		border: 5px solid var(--brand);
		background: var(--brand);
		font-size: 16px;
		line-height: 20px;
	}

	.govuk-notification-banner__content {
		padding: 10px;
		background: var(--bg-body);
		color: var(--text);
	}

	.govuk-notification-banner__heading {
		margin: 0;
		font-size: 18px;
		line-height: 25px;
		font-weight: 700;
	}

	@media (min-width: 641px) {
		.govuk-notification-banner__content {
			padding: 15px;
		}

		.govuk-notification-banner__heading {
			font-size: 19px;
		}
	}
</style>
