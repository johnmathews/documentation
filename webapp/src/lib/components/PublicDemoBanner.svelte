<!--
	GOV.UK notification banner (neutral, blue) shown on every page in the public demo.
	It is the first full-width band of the page, above the header (John, 2026-12-11: the notice right at the top),
	not a block before each page's h1 as GOV.UK places it, because /chat is a fixed-height full-bleed page: a banner
	inside the scrolling content would push its input below the fold. The layout counts its height in
	--header-height.
-->
<div
	id="public-demo-banner"
	class="govuk-notification-banner"
	role="region"
	aria-labelledby="public-demo-banner-title"
>
	<div class="govuk-notification-banner__header">
		<h2 class="govuk-notification-banner__title" id="public-demo-banner-title">Important</h2>
	</div>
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
		border-top: 0;
		background: var(--brand);
		font-size: 16px;
		line-height: 20px;
	}

	.govuk-notification-banner__header {
		padding: 2px 10px 5px;
	}

	.govuk-notification-banner__title {
		margin: 0;
		color: #ffffff;
		font-size: 16px;
		line-height: 20px;
		font-weight: 700;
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
		.govuk-notification-banner__header {
			padding: 2px 15px 5px;
		}

		.govuk-notification-banner__title {
			font-size: 19px;
			line-height: 25px;
		}

		.govuk-notification-banner__content {
			padding: 15px;
		}

		.govuk-notification-banner__heading {
			font-size: 19px;
		}
	}
</style>
