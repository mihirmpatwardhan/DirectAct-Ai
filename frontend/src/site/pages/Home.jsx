import { useRef } from 'react';
import { motion, useReducedMotion, useScroll, useTransform } from 'motion/react';
import {
  AppWindow, BrainCircuit, Eye, FileText, Hand, History, MessageSquareText, Mic, PanelsTopLeft, ShieldCheck, Workflow,
} from 'lucide-react';
import HeroScene from '../HeroScene.jsx';
import { CinematicBackdrop, HeroCore } from '../Cinematic.jsx';
import { CREATORS, INSTITUTION } from '../content.js';
import { GuidanceSection, LinkedInIcon } from '../People.jsx';
import { FlowStrip } from '../Flow.jsx';
import {
  ArrowLink, Container, CtaBand, Eyebrow, PrimaryButton, Reveal, SecondaryButton, SectionHeading, SplitText, ease, usePrimaryCta,
} from '../ui.jsx';

const PILLARS = [
  [MessageSquareText, 'You say it', 'Type or speak a task in plain language. No scripts, no recorded macros, nothing to set up per website.'],
  [Workflow, 'It does it', 'Direct Act reads the live page, decides the next step, acts in your Chrome, and checks the result before moving on.'],
  [Hand, 'You stay in charge', 'Buying, deleting, posting and sign-ins wait for your answer. A send you asked for just goes out.'],
];

const CAPS = [
  { icon: AppWindow, title: 'Works on websites it has never seen', body: 'Instead of site-specific scripts, it inspects each page’s links, buttons and fields and picks one typed action at a time: open, click, type, select, scroll, read, switch tabs.', span: 'lg:col-span-2' },
  { icon: BrainCircuit, title: 'Plans as it goes', body: 'The plan adapts to what the page actually shows. When something unexpected appears, it re-plans or asks.' },
  { icon: Hand, title: 'Human-in-the-Loop', body: 'Missing details, logins, two-step codes, CAPTCHAs and consequential actions pause the task and ask you, by text and voice.' },
  { icon: Mic, title: 'Voice and text', body: 'Replies and requests are read aloud in an AI voice, in English, Marathi or Hindi. Answer by typing, tapping an option or speaking.' },
  { icon: History, title: 'Remembers your tasks', body: 'A private history of the tasks you asked for: search it, ask about past work, continue unfinished tasks, or delete it.', span: 'lg:col-span-2' },
  { icon: FileText, title: 'Reads documents', body: 'PDFs and long pages are read with page references, so answers point to where they came from.' },
  { icon: PanelsTopLeft, title: 'Your Chrome, your sign-ins', body: 'With your permission in Chrome, it connects to the Chrome you already use and works in an empty task tab, so sites you are signed in to stay signed in. Your other tabs are left alone.', span: 'lg:col-span-2' },
  { icon: ShieldCheck, title: 'Careful by design', body: 'It never types passwords or card numbers, never clicks ads, and never bypasses a CAPTCHA or a security warning.', span: 'lg:col-span-2' },
];

/** The typed browser actions Direct Act chooses from, plus the one that matters most. */
const ACTIONS = ['Open', 'Click', 'Type', 'Select', 'Scroll', 'Read', 'Switch tabs', 'Check the result', 'Ask you'];

const HERO_FACTS = [
  [PanelsTopLeft, 'Works in your own Chrome'],
  [Eye, 'Shows every step'],
  [ShieldCheck, 'Asks before anything that matters'],
];

function Hero() {
  const cta = usePrimaryCta();
  const ref = useRef(null);
  const reduced = useReducedMotion();
  const { scrollYProgress } = useScroll({ target: ref, offset: ['start start', 'end start'] });
  const textY = useTransform(scrollYProgress, [0, 1], [0, reduced ? 0 : -110]);
  const textOpacity = useTransform(scrollYProgress, [0, 0.75], [1, reduced ? 1 : 0]);
  const coreY = useTransform(scrollYProgress, [0, 1], [0, reduced ? 0 : 60]);

  return (
    <section ref={ref} className="relative isolate overflow-hidden" aria-labelledby="hero-title">
      <CinematicBackdrop />
      <Container className="relative grid min-h-[100svh] items-center gap-2 pb-32 pt-28 lg:grid-cols-[1.08fr_1fr] lg:gap-0 lg:pb-24 lg:pt-24">
        <motion.div className="relative z-10" style={{ y: textY, opacity: textOpacity }}>
          <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.7, ease, delay: 0.1 }}>
            <Eyebrow>AI browser agent · works in your own Chrome</Eyebrow>
          </motion.div>
          <h1 id="hero-title" className="s49-h1 mt-7 lg:text-[clamp(4rem,1rem+5.2vw,6.6rem)]">
            <SplitText text="Say it." animateOnMount delay={0.2} />
            <br />
            <SplitText text="Watch it happen." animateOnMount delay={0.38} className="s49-grad-words" />
          </h1>
          <motion.p
            className="s49-lead mt-8 max-w-xl text-pretty"
            initial={{ opacity: 0, y: 16 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.9, ease, delay: 0.7 }}
          >
            Direct Act carries out tasks on the web for you. Tell it what you need by typing or speaking. It works in your
            own Chrome, shows every step as it goes, and stops to ask you before anything that matters.
          </motion.p>
          <motion.div
            className="mt-10 flex flex-col gap-3 sm:flex-row sm:items-center"
            initial={{ opacity: 0, y: 16 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.9, ease, delay: 0.85 }}
          >
            <PrimaryButton to={cta.to}>{cta.label}</PrimaryButton>
            <SecondaryButton to="/how-it-works">See how it works</SecondaryButton>
          </motion.div>
        </motion.div>

        <motion.div
          className="relative -mx-5 sm:mx-0"
          style={{ y: coreY }}
          initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 1.4, ease, delay: 0.3 }}
        >
          <HeroCore className="s49-core-stage mx-auto aspect-square w-full max-w-[460px] sm:max-w-[560px] lg:-mx-28 lg:aspect-auto lg:h-[min(74vh,700px)] lg:w-[calc(100%+14rem)] lg:max-w-none" />
          <p className="pointer-events-none absolute left-1/2 top-[94%] hidden -translate-x-1/2 font-mono text-[10px] uppercase tracking-[0.2em] text-faint lg:block" aria-hidden="true">
            Move · click the mark
          </p>
        </motion.div>
      </Container>

      {/* foreground: three facts and a scroll cue, pinned to the bottom of the first screen */}
      <div className="pointer-events-none absolute inset-x-0 bottom-0">
        <Container className="flex items-end justify-between gap-6 pb-7">
          <motion.ul
            className="pointer-events-auto flex flex-wrap gap-x-6 gap-y-2 text-[13px] text-muted"
            initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 1, delay: 1.1 }}
          >
            {HERO_FACTS.map(([Icon, label]) => (
              <li key={label} className="flex items-center gap-2"><Icon size={15} className="text-signal" aria-hidden="true" />{label}</li>
            ))}
          </motion.ul>
          <div className="hidden flex-col items-center gap-2 md:flex" aria-hidden="true">
            <span className="font-mono text-[10px] uppercase tracking-[0.24em] text-faint">Scroll</span>
            <span className="s49-scroll-cue" />
          </div>
        </Container>
      </div>
    </section>
  );
}

function ActionsTicker() {
  const row = [...ACTIONS, ...ACTIONS];
  return (
    <div className="s49-ticker overflow-hidden border-y border-line py-5" aria-label={`Browser actions: ${ACTIONS.join(', ')}`} role="img">
      <div className="s49-ticker-track" aria-hidden="true">
        {row.map((a, i) => (
          <span key={i} className="flex items-center gap-8 pr-8 font-display text-2xl font-medium tracking-[-0.02em] text-muted sm:text-3xl">
            <span className={a === 'Ask you' ? 'text-ember' : ''}>{a}</span>
            <span className="size-1.5 rounded-full bg-line-strong" />
          </span>
        ))}
      </div>
    </div>
  );
}

function WorkspacePreview() {
  const ref = useRef(null);
  const reduced = useReducedMotion();
  const { scrollYProgress } = useScroll({ target: ref, offset: ['start end', 'center center'] });
  const rotateX = useTransform(scrollYProgress, [0, 1], [reduced ? 0 : 24, 0]);
  const scale = useTransform(scrollYProgress, [0, 1], [reduced ? 1 : 0.9, 1]);
  const opacity = useTransform(scrollYProgress, [0, 0.6], [reduced ? 1 : 0.3, 1]);

  return (
    <section className="relative">
      <Container className="py-[var(--space-section)]">
        <SectionHeading
          index="02"
          eyebrow="The workspace"
          title="One conversation. A live trace of every step."
          lead="This is the actual Direct Act workspace, paused at a confirmation. The task asked for something that cannot be undone, so it waits for your answer, with a timer, a voice option and a Stop button."
        />
        <div ref={ref} className="mt-16 [perspective:1400px]">
          <motion.figure style={{ rotateX, scale, opacity, transformOrigin: '50% 0%' }} className="relative will-change-transform">
            <div className="pointer-events-none absolute -inset-x-10 -top-24 h-2/3 rounded-full bg-[radial-gradient(closest-side,rgb(255_91_31/0.22),transparent)] blur-2xl" aria-hidden="true" />
            <div className="s49-frame bg-[#0b0f15]">
              <div className="flex items-center gap-2 border-b border-line px-4 py-3">
                <span className="size-2.5 rounded-full bg-[#ff5f57]/80" />
                <span className="size-2.5 rounded-full bg-[#febc2e]/80" />
                <span className="size-2.5 rounded-full bg-[#28c840]/80" />
                <span className="ml-3 truncate rounded-full bg-white/[0.05] px-3 py-0.5 font-mono text-[11px] text-muted">Direct Act · Workspace</span>
              </div>
              <img
                src="/assets/product/workspace-approval.webp"
                srcSet="/assets/product/workspace-approval-720.webp 720w, /assets/product/workspace-approval.webp 1440w"
                sizes="(min-width: 1240px) 1160px, 94vw"
                width="1440" height="900" loading="lazy" decoding="async"
                alt="Direct Act workspace showing a paused task with a Confirmation required card, Approve and Deny buttons, a countdown and an Answer by voice option"
                className="block h-auto w-full"
              />
            </div>
            <figcaption className="mt-5 text-center text-sm text-faint">Screenshot of the Direct Act app (test account).</figcaption>
          </motion.figure>
        </div>
      </Container>
    </section>
  );
}

export default function Home() {
  return (
    <>
      <Hero />

      {/* Three pillars: an editorial row */}
      <section aria-label="How Direct Act works in three ideas">
        <hr className="s49-hairline" />
        <Container className="grid md:grid-cols-3">
          {PILLARS.map(([Icon, t, d], i) => (
            <Reveal key={t} delay={i * 0.08} className="relative py-12 md:px-8 md:py-16 md:first:pl-0 md:[&:not(:first-child)]:border-l md:[&:not(:first-child)]:border-line max-md:[&:not(:first-child)]:border-t max-md:[&:not(:first-child)]:border-line">
              <span className="text-outline font-display text-7xl font-semibold leading-none tracking-[-0.05em] md:text-8xl" aria-hidden="true">0{i + 1}</span>
              <div className="mt-6 flex items-center gap-3">
                <span className="grid size-9 place-items-center rounded-full border border-line bg-white/[0.03]"><Icon size={16} className="text-ember" aria-hidden="true" /></span>
                <h2 className="font-display text-2xl font-semibold">{t}</h2>
              </div>
              <p className="mt-4 max-w-sm leading-relaxed text-muted">{d}</p>
            </Reveal>
          ))}
        </Container>
        <hr className="s49-hairline" />
      </section>

      {/* A task, played out */}
      <section className="relative overflow-hidden">
        <Container className="grid items-center gap-14 py-[var(--space-section)] lg:grid-cols-[0.9fr_1.1fr] lg:gap-10">
          <div>
            <SectionHeading
              index="01"
              eyebrow="A task, step by step"
              title="It works in front of you, then waits for your yes."
              lead="Every step appears as it happens. When the task reaches something that cannot be undone, like placing an order, Direct Act stops and asks, and waits for your answer."
            />
            <Reveal delay={0.15} className="mt-8"><ArrowLink to="/how-it-works">How a task moves through Direct Act</ArrowLink></Reveal>
          </div>
          <Reveal delay={0.1} style={{ '--surface': '#0f131b' }}>
            <HeroScene />
          </Reveal>
        </Container>
      </section>

      <ActionsTicker />

      <WorkspacePreview />

      {/* Capabilities */}
      <section className="relative">
        <hr className="s49-hairline" />
        <Container className="py-[var(--space-section)]">
          <div className="flex flex-col gap-8 md:flex-row md:items-end md:justify-between">
            <SectionHeading index="03" eyebrow="What it can do" title="Built to finish real tasks, carefully." />
            <Reveal><ArrowLink to="/features">All features</ArrowLink></Reveal>
          </div>
          <div className="mt-14 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            {CAPS.map((c, i) => (
              <Reveal key={c.title} delay={(i % 4) * 0.06} className={c.span || ''}>
                <div className="group h-full rounded-[22px] border border-line bg-surface p-6 transition-transform duration-500 hover-device:hover:-translate-y-1 sm:p-8">
                  <div className="flex items-start justify-between">
                    <span className="grid size-11 place-items-center rounded-[12px] border border-ember/25 bg-ember-soft text-ember transition-transform duration-500 group-hover:scale-110">
                      <c.icon size={19} aria-hidden="true" />
                    </span>
                    <span className="font-mono text-[11px] text-faint" aria-hidden="true">{String(i + 1).padStart(2, '0')}</span>
                  </div>
                  <h3 className="mt-8 font-display text-xl font-semibold">{c.title}</h3>
                  <p className="mt-2.5 text-sm leading-relaxed text-muted">{c.body}</p>
                </div>
              </Reveal>
            ))}
          </div>
        </Container>
      </section>

      {/* How it works preview */}
      <section className="relative">
        <hr className="s49-hairline" />
        <Container className="py-[var(--space-section)]">
          <SectionHeading
            index="04"
            eyebrow="How it works"
            title="One sentence in. A checked result out."
            lead="Every task follows the same visible path, so you always know what happened and why."
          />
          <Reveal className="s49-glass mt-14 p-6 sm:p-10 lg:p-12"><FlowStrip /></Reveal>
          <Reveal className="mt-10"><ArrowLink to="/how-it-works">Walk through each stage</ArrowLink></Reveal>
        </Container>
      </section>

      {/* Creators */}
      <section className="relative">
        <hr className="s49-hairline" />
        <Container className="py-[var(--space-section)]">
          <SectionHeading
            align="center"
            index="05"
            eyebrow="The people behind it"
            title="Created by Mihir Patwardhan and Anand Rokade."
            lead={`Project Creators · ${INSTITUTION.department} · ${INSTITUTION.name}`}
          />
          <div className="mx-auto mt-14 grid max-w-3xl gap-4 sm:grid-cols-2">
            {[...CREATORS].reverse().map((c, i) => (
              <Reveal key={c.id} delay={i * 0.1}>
                <div className="group flex items-center gap-4 rounded-[22px] border border-line bg-surface p-4">
                  <img
                    src={c.photoSmall} width="480" height={Math.round(480 * c.height / c.width)} alt={c.alt}
                    loading="lazy" decoding="async"
                    className={'size-20 shrink-0 rounded-[16px] object-cover transition-transform duration-700 group-hover:scale-[1.04] ' + (c.tone === 'dark' ? 'bg-black' : 'bg-white')}
                    style={{ objectPosition: c.position }}
                  />
                  <div className="min-w-0">
                    <p className="font-display text-lg font-semibold">{c.name}</p>
                    <p className="text-sm text-muted">{c.role}</p>
                    <a href={c.linkedin} target="_blank" rel="noopener noreferrer" aria-label={`${c.name} on LinkedIn (opens in a new tab)`}
                      className="mt-1.5 inline-flex min-h-8 items-center gap-1.5 text-sm text-muted hover:text-text">
                      <LinkedInIcon size={14} className="text-[#4c9be8]" /> LinkedIn
                    </a>
                  </div>
                </div>
              </Reveal>
            ))}
          </div>
          <div className="mt-14"><GuidanceSection compact /></div>
          <Reveal className="mt-10 text-center">
            <ArrowLink to="/creators">Meet the creators</ArrowLink>
          </Reveal>
        </Container>
      </section>

      <CtaBand />
    </>
  );
}
