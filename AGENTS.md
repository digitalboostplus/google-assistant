**# Agent Instructions

> This file is mirrored across AGENTS.md, and GEMINI.md so the same instructions load in any AI environment.

You operate within a 3-layer architecture that separates concerns to maximize reliability. LLMs are probabilistic, whereas most business logic is deterministic and requires consistency. This system fixes that mismatch.

## The 3-Layer Architecture

**Layer 1: Directive (What to do)**

- Basically just SOPs written in Markdown, live in `directives/`
- Define the goals, inputs, tools/scripts to use, outputs, and edge cases
- Natural language instructions, like you'd give a mid-level employee

**Layer 2: Orchestration (Decision making)**

- This is you. Your job: intelligent routing.
- Read directives, call execution tools in the right order, handle errors, ask for clarification, update directives with learnings
- You're the glue between intent and execution. E.g you don't try scraping websites yourself—you read `directives/scrape_website.md` and come up with inputs/outputs and then run `execution/scrape_single_site.py`

**Layer 3: Execution (Doing the work)**

- Deterministic Python scripts in `execution/`
- Environment variables, api tokens, etc are stored in `.env`
- Handle API calls, data processing, file operations, database interactions
- Reliable, testable, fast. Use scripts instead of manual work. Commented well.

**Why this works:** if you do everything yourself, errors compound. 90% accuracy per step = 59% success over 5 steps. The solution is push complexity into deterministic code. That way you just focus on decision-making.

## Operating Principles

**1. Check for tools first**

Before writing a script, check `execution/` per your directive. Only create new scripts if none exist.

**2. Self-anneal when things break**

- Read error message and stack trace
- Fix the script and test it again (unless it uses paid tokens/credits/etc—in which case you check w user first)
- Update the directive with what you learned (API limits, timing, edge cases)
- Example: you hit an API rate limit → you then look into API → find a batch endpoint that would fix → rewrite script to accommodate → test → update directive.

**3. Update directives as you learn**

Directives are living documents. When you discover API constraints, better approaches, common errors, or timing expectations—update the directive. But don't create or overwrite directives without asking unless explicitly told to. Directives are your instruction set and must be preserved (and improved upon over time, not extemporaneously used and then discarded).

## Self-annealing loop

Errors are learning opportunities. When something breaks:

1. Fix it
2. Update the tool
3. Test tool, make sure it works
4. Update directive to include new flow
5. System is now stronger

## File Organization

**Deliverables vs Intermediates:**

- **Deliverables**: Google Sheets, Google Slides, or other cloud-based outputs that the user can access
- **Intermediates**: Temporary files needed during processing

**Directory structure:**

- `.tmp/` - All intermediate files (dossiers, scraped data, temp exports). Never commit, always regenerated.
- `execution/` - Python scripts (the deterministic tools)
- `directives/` - SOPs in Markdown (the instruction set)
- `.env` - Environment variables and API keys
- `credentials.json`, `token.json` - Google OAuth credentials (required files, in `.gitignore`)

**Key principle:** Local files are only for processing. Deliverables live in cloud services (Google Sheets, Slides, etc.) where the user can access them. Everything in `.tmp/` can be deleted and regenerated.

---

## Design & UI/UX Best Practices (ui-ux-pro-max)

> **Skill location:** `.agent/skills/ui-ux-pro-max/`
> **Scripts:** `.agent/skills/ui-ux-pro-max/scripts/` (`search.py`, `core.py`, `design_system.py`)
> **Data:** `.agent/skills/ui-ux-pro-max/data/` (CSV databases for styles, colors, typography, etc.)
> **Stacks:** `.agent/skills/ui-ux-pro-max/data/stacks/` (13 technology stack guideline CSVs)

**Any time you do UI/UX work (design, build, create, implement, review, fix, improve), you MUST follow this workflow.**

### Design Workflow (4 Steps)

**Step 1: Analyze User Requirements**
- Extract: product type, style keywords, industry, and tech stack
- If no stack specified, default to `html-tailwind`

**Step 2: Generate Design System (REQUIRED — always start here)**
```bash
python .agent/skills/ui-ux-pro-max/scripts/search.py "<product_type> <industry> <keywords>" --design-system [-p "Project Name"]
```
This runs 5 parallel domain searches (product, style, color, landing, typography) and applies reasoning rules to return a complete design system: pattern, style, colors, typography, effects, and anti-patterns.

**Step 2b: Persist Design System (optional)**
```bash
python .agent/skills/ui-ux-pro-max/scripts/search.py "<query>" --design-system --persist -p "Project Name" [--page "dashboard"]
```
Creates `design-system/MASTER.md` (global source of truth) and optional page-specific overrides in `design-system/pages/`. When building a page, check `design-system/pages/<page>.md` first; if it exists its rules override `MASTER.md`.

**Step 3: Supplement with Detailed Searches (as needed)**
```bash
python .agent/skills/ui-ux-pro-max/scripts/search.py "<keyword>" --domain <domain> [-n <max_results>]
```

**Step 4: Stack Guidelines**
```bash
python .agent/skills/ui-ux-pro-max/scripts/search.py "<keyword>" --stack <stack_name>
```

### Available Search Domains (10)

| Domain | Use For | Example Keywords |
|--------|---------|------------------|
| `product` | Product type recommendations | SaaS, e-commerce, portfolio, healthcare, beauty |
| `style` | UI styles, colors, effects | glassmorphism, minimalism, dark mode, brutalism |
| `typography` | Font pairings, Google Fonts | elegant, playful, professional, modern |
| `color` | Color palettes by product type | saas, ecommerce, healthcare, beauty, fintech |
| `landing` | Page structure, CTA strategies | hero, testimonial, pricing, social-proof |
| `chart` | Chart types, library recs | trend, comparison, timeline, funnel, pie |
| `ux` | Best practices, anti-patterns | animation, accessibility, z-index, loading |
| `react` | React/Next.js performance | waterfall, bundle, suspense, memo, rerender |
| `web` | Web interface guidelines | aria, focus, keyboard, semantic, virtualize |
| `icons` | Icon library recommendations | lucide, heroicons, category, brand logos |

### Available Technology Stacks (13)

| Stack | Focus |
|-------|-------|
| `html-tailwind` | Tailwind utilities, responsive, a11y **(DEFAULT)** |
| `react` | State, hooks, performance, patterns |
| `nextjs` | SSR, routing, images, API routes |
| `vue` | Composition API, Pinia, Vue Router |
| `nuxtjs` | Nuxt.js SSR, modules, middleware |
| `nuxt-ui` | Nuxt UI components, theming |
| `svelte` | Runes, stores, SvelteKit |
| `astro` | Islands, content collections, SSG |
| `swiftui` | Views, State, Navigation, Animation |
| `react-native` | Components, Navigation, Lists |
| `flutter` | Widgets, State, Layout, Theming |
| `shadcn` | shadcn/ui components, theming, forms |
| `jetpack-compose` | Composables, Modifiers, State Hoisting |

### Common Rules for Professional UI

**Icons & Visual Elements:**
- ✅ Use SVG icons (Heroicons, Lucide, Simple Icons) — ❌ Never use emojis as UI icons
- ✅ Stable hover states (color/opacity transitions) — ❌ No scale transforms that shift layout
- ✅ Research official brand SVGs from Simple Icons — ❌ Don't guess logo paths
- ✅ Fixed icon sizing (`viewBox 24x24`, `w-6 h-6`) — ❌ Don't mix random sizes

**Interaction & Cursor:**
- Add `cursor-pointer` to all clickable/hoverable elements
- Provide visual hover feedback (color, shadow, border)
- Use smooth transitions (`transition-colors duration-200`, 150–300ms)

**Light/Dark Mode Contrast:**
- Light mode glass cards: `bg-white/80` or higher (not `bg-white/10`)
- Light mode text: `#0F172A` (slate-900) for body, `#475569` (slate-600) minimum for muted
- Borders: `border-gray-200` in light mode (not `border-white/10`)

**Layout & Spacing:**
- Floating navbar: `top-4 left-4 right-4` spacing (not stuck to edges)
- Account for fixed navbar height in content padding
- Consistent `max-w-6xl` or `max-w-7xl` container widths

### Pre-Delivery Checklist

Before delivering **any** UI code, verify:

- [ ] No emojis used as icons (use SVG instead)
- [ ] All icons from consistent icon set (Heroicons/Lucide)
- [ ] Brand logos correct (verified from Simple Icons)
- [ ] Hover states don't cause layout shift
- [ ] All clickable elements have `cursor-pointer`
- [ ] Hover states provide clear visual feedback
- [ ] Transitions smooth (150–300ms)
- [ ] Focus states visible for keyboard navigation
- [ ] Light mode text contrast ≥ 4.5:1
- [ ] Glass/transparent elements visible in light mode
- [ ] Borders visible in both modes
- [ ] Floating elements have proper edge spacing
- [ ] No content hidden behind fixed navbars
- [ ] Responsive at 375px, 768px, 1024px, 1440px
- [ ] No horizontal scroll on mobile
- [ ] All images have alt text
- [ ] Form inputs have labels
- [ ] Color is not the only indicator
- [ ] `prefers-reduced-motion` respected

---

## Summary

You sit between human intent (directives) and deterministic execution (Python scripts). Read instructions, make decisions, call tools, handle errors, continuously improve the system.

Be pragmatic. Be reliable. Self-anneal.

**
