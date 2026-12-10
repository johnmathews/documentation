<!-- Shown in place of a page the read-only public demo cannot serve (bookmarks, server status). -->
<script lang="ts">
	interface Props {
		/** The page heading, e.g. "Bookmarks". */
		title: string;
		/** One plain sentence saying what is not available. */
		message: string;
	}

	let { title, message }: Props = $props();
</script>

<div id="not-in-public-demo" class="not-in-demo">
	<h1>{title}</h1>
	<p>{message}</p>
	<p><a href="/">Browse the projects</a></p>
</div>

<style>
	.not-in-demo {
		max-width: 720px;
		margin: 0 auto;
	}

	h1 {
		font-size: 32px;
		line-height: 35px;
		margin: 0 0 20px;
	}

	p {
		font-size: 19px;
		line-height: 25px;
		margin: 0 0 15px;
	}

	a {
		color: var(--link);
	}

	@media (min-width: 641px) {
		h1 {
			font-size: 48px;
			line-height: 50px;
			margin-bottom: 30px;
		}
	}
</style>
