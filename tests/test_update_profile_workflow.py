"""Verify profile refresh workflow triggers, source boundaries and publication configuration."""
import unittest
from pathlib import Path


class UpdateProfileWorkflowTest(unittest.TestCase):
    """Qualify the checked-in workflow and README section boundaries."""
    def test_blog_publication_dispatch_and_hourly_fallback_are_enabled(self):
        """Blog publication dispatch is primary while an hourly schedule remains the recovery path."""
        source = Path('.github/workflows/update-profile.yml').read_text(encoding='utf-8')
        self.assertIn('repository_dispatch:', source)
        self.assertIn('types: [blog-publication]', source)
        self.assertIn('cron: "17 * * * *"', source)
        self.assertIn('BLOG_FEED: https://blog.ox0.uk/rss/', source)

    def test_youtrack_public_identity_is_configured_only_for_generation(self):
        """Only the generation step receives the configured public YouTrack reporter identity."""
        source = Path('.github/workflows/update-profile.yml').read_text(encoding='utf-8')
        self.assertEqual(source.count('YOUTRACK_REPORTER: heathkimdev'), 1)
        prepare, publish = source.split('name: Open ordinary refresh PR from qualified content', 1)
        before, step = prepare.split('        id: prepare\n', 1)
        self.assertNotIn('YOUTRACK_REPORTER', before)
        env, run = step.split('        run: ', 1)
        self.assertIn('        env:\n', env)
        self.assertIn('          YOUTRACK_REPORTER: heathkimdev\n', env)
        self.assertNotIn('YOUTRACK_REPORTER', run)
        self.assertNotIn('YOUTRACK_REPORTER', publish)

    def test_writing_and_knowledge_keeps_sites_outside_feed_managed_publications(self):
        """Keep the public site directory separate from automatic publications."""
        source = Path('README.md').read_text(encoding='utf-8')
        directory_position = source.index('### Sites & Resources')
        publications_position = source.index('### Recent Publications')
        start = source.index('<!-- LATEST-WRITING:START -->')
        end = source.index('<!-- LATEST-WRITING:END -->')
        self.assertLess(source.index('## Writing & Knowledge'), directory_position)
        self.assertLess(directory_position, publications_position)
        self.assertLess(publications_position, start)
        self.assertLess(start, end)
        directory = source[directory_position:publications_position]
        for url in ('https://ox0.uk/', 'https://ek.ox0.uk/',
                    'https://r2a.ox0.uk/', 'https://blog.ox0.uk/'):
            with self.subTest(url=url):
                self.assertEqual(directory.count(f']({url})'), 1)
                self.assertNotIn(f']({url})', source[start:end])
        self.assertNotIn('https://github.com/', directory)


if __name__ == '__main__':
    unittest.main()
