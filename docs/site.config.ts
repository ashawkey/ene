export interface NavigationPage {
  slug: string
  label?: string
}

export interface NavigationSection {
  title: string
  pages: readonly NavigationPage[]
}

export const siteConfig = {
  title: 'Ene Documentation',
  description:
    'Documentation for Ene, a Python-first AI coding agent with a browser Web UI, detachable live sessions, and reusable skills.',
  navigation: [
    {
      title: 'Getting Started',
      pages: [{ slug: '' }],
    },
    {
      title: 'Usage',
      pages: [
        { slug: 'web-ui' },
        { slug: 'commands' },
        { slug: 'tools' },
        { slug: 'personas' },
      ],
    },
    {
      title: 'Skills',
      pages: [{ slug: 'skills' }, { slug: 'bundled-skills' }, { slug: 'library' }],
    },
  ] satisfies readonly NavigationSection[],
}
