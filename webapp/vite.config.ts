import adapter from '@sveltejs/adapter-node';
import { sveltekit } from '@sveltejs/kit/vite';
import { svelteTesting } from '@testing-library/svelte/vite';
import { defineConfig } from 'vitest/config';

export default defineConfig({
	plugins: [
		// SvelteKit 3 takes its configuration here; svelte.config.js is no longer read.
		sveltekit({
			adapter: adapter({ out: 'build' }),
			// Kit 3 removed the built-in $lib alias; keep it for the existing imports.
			alias: { $lib: 'src/lib' },
			// Forwarded to vite-plugin-svelte: runes mode for our code, not for dependencies.
			dynamicCompileOptions: ({ filename }) =>
				filename.includes('node_modules') ? undefined : { runes: true }
		}),
		svelteTesting()
	],
	test: {
		include: ['src/**/*.test.ts'],
		environment: 'jsdom',
		coverage: {
			provider: 'v8',
			reporter: ['text', 'html'],
			reportsDirectory: 'coverage',
			include: ['src/**/*.{ts,svelte}'],
			exclude: ['src/**/*.test.ts', 'src/**/*.d.ts', 'src/app.d.ts']
		}
	}
});
