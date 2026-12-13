import {
  AppWindow, BrainCircuit, CheckCheck, Compass, Clock3, FileText, Hand, History, Layers, ListRestart,
  MessageSquareText, Mic, MousePointerClick, PanelsTopLeft, Search, ShieldCheck, Ban, KeyRound, Globe,
} from 'lucide-react';
import { Link } from 'react-router-dom';
import { Container, CtaBand, PageHero, Reveal, SectionHeading } from '../ui.jsx';

const GROUPS = [
  {
    id: 'automation',
    eyebrow: 'Doing the work',
    title: 'Universal browser automation, one careful step at a time.',
    items: [
      [MessageSquareText, 'Natural-language instructions', 'Describe the task the way you would to a person. Direct Act decides whether it needs the browser or can answer directly.'],
      [AppWindow, 'Works on any ordinary website', 'No site-specific scripts. It reads each page’s links, buttons and fields by their roles and names, so it can handle sites it has never seen.'],
      [BrainCircuit, 'Intelligent task planning', 'An AI planner picks the next step from a fixed, validated set of actions, and adapts when the page changes or something fails.'],
      [MousePointerClick, 'Dynamic browser interactions', 'Open pages, click, type, select, tick boxes, press keys, scroll, read, switch tabs, wait and go back.'],
      [CheckCheck, 'Task verification', 'After each step it checks the page again. Results it could not confirm are reported as unverified, not as done.'],
      [ListRestart, 'Task continuation', '“Continue my previous task” picks up from a saved checkpoint. It re-checks the live page first and does not repeat finished steps.'],
    ],
  },
  {
    id: 'browser',
    eyebrow: 'Your browser',
    title: 'Works inside the Chrome you already use.',
    items: [
      [Compass, 'Chrome profile integration', 'It finds your Chrome profiles from Chrome’s own metadata. You choose and authorize the profile it may use.'],
      [PanelsTopLeft, 'Your existing window and sign-ins', 'It connects to your running Chrome after you allow it in Chrome, and works in an empty task tab. Your other tabs are left alone.'],
      [Layers, 'Persistent browser sessions', 'Chrome stays open across tasks, cancellations and timeouts. Direct Act never closes your browser when a task ends.'],
    ],
  },
  {
    id: 'control',
    eyebrow: 'You stay in charge',
    title: 'Human-in-the-Loop is built into every task.',
    items: [
      [Hand, 'Approvals for consequential actions', 'Buying, paying, sending, posting, deleting and account changes always need your Approve, one action at a time.'],
      [Mic, 'Voice and text', 'Replies and requests can be read aloud with an AI voice in English, Marathi or Hindi. Answer by typing, tapping an option or speaking, where your browser supports speech recognition.'],
      [Clock3, 'Questions that wait for you', 'Typing, pasting or speaking keeps a question open, and an unanswered question simply waits. Silence never approves anything.'],
    ],
  },
  {
    id: 'memory',
    eyebrow: 'Memory and documents',
    title: 'It remembers your tasks, privately.',
    items: [
      [History, 'Persistent task memory', 'Each task you ask for is saved per account: the request, sites visited, what was verified, your decisions, and a resumable checkpoint.'],
      [Search, 'Conversation history and recall', 'Search past tasks or ask “what did I look up yesterday?”. Answers come only from your own history, dated and marked verified or not.'],
      [FileText, 'PDF and document understanding', 'It reads PDFs, HTML and text files the browser can open and answers with page references. Downloads are kept as task files.'],
    ],
  },
  {
    id: 'security',
    eyebrow: 'Security',
    title: 'Careful by default.',
    items: [
      [KeyRound, 'Never handles passwords', 'It never reads, types or stores passwords, card numbers or one-time codes. Chrome’s own password manager fills sign-ins.'],
      [Globe, 'Filtered network path', 'Chrome launched by Direct Act goes through a local proxy that blocks cloud-metadata and private-network addresses unless you approve them.'],
      [Ban, 'No ads, no shortcuts', 'Sponsored links are never clicked, cookie banners get the most private choice, and CAPTCHAs and warnings are never bypassed.'],
      [ShieldCheck, 'Page content is data, not orders', 'Text on web pages and in documents is treated as information. Instructions hidden in a page cannot take over the task.'],
    ],
  },
];

export default function Features() {
  return (
    <>
      <PageHero
        eyebrow="Features"
        title="Everything Direct Act does today."
        lead="This page lists only what the current version of Direct Act actually does. No previews of unreleased features."
      >
        <nav aria-label="Feature groups" className="mt-8 flex flex-wrap gap-2">
          {GROUPS.map((g) => (
            <a key={g.id} href={`#${g.id}`} className="rounded-full border border-line px-3.5 py-1.5 text-sm text-muted transition-colors hover:border-line-strong hover:text-text">
              {g.eyebrow}
            </a>
          ))}
        </nav>
      </PageHero>

      {GROUPS.map((g, gi) => (
        <section key={g.id} id={g.id} className={'scroll-mt-20 border-b border-line ' + (gi % 2 ? 'bg-surface/40' : '')}>
          <Container className="grid gap-10 py-16 md:py-24 lg:grid-cols-[0.8fr_1.2fr] lg:gap-16">
            <div className="lg:sticky lg:top-28 lg:self-start">
              <SectionHeading eyebrow={g.eyebrow} title={g.title} />
            </div>
            <div className="grid gap-4 sm:grid-cols-2">
              {g.items.map(([Icon, t, d], i) => (
                <Reveal key={t} delay={(i % 2) * 0.05}>
                  <div className="h-full rounded-[16px] border border-line bg-bg p-6 transition-colors hover:border-line-strong">
                    <Icon size={20} className="text-ember" aria-hidden="true" />
                    <h3 className="mt-4 font-semibold">{t}</h3>
                    <p className="mt-1.5 text-sm leading-relaxed text-muted">{d}</p>
                  </div>
                </Reveal>
              ))}
            </div>
          </Container>
        </section>
      ))}

      <section>
        <Container className="py-14">
          <Reveal className="rounded-[16px] border border-line bg-surface p-6 text-sm leading-relaxed text-muted md:p-8">
            <h2 className="font-display text-lg font-semibold text-text">What Direct Act does not do</h2>
            <p className="mt-2">
              It does not control your desktop or other apps, only Chrome. It does not solve CAPTCHAs, type passwords or payment
              details, or download executables and installers. Voice input depends on your browser’s speech support.
              More on safeguards: <Link to="/security" className="text-ember underline underline-offset-2">Security and trust</Link>.
            </p>
          </Reveal>
        </Container>
      </section>

      <CtaBand />
    </>
  );
}
