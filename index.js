const { chromium } = require('playwright');
const fs = require('fs');
const simpleGit = require('simple-git');
const simpleGit = require('simple-git');
const git = simpleGit();

// GitHub config - token removed from source, use git credentials instead
const REPO_URL = 'https://github.com/travis-diaz/yes.git';

// Schedule: run once per day, max 7 attempts due to Telegram rate limit
const cron = require('node-cron');

// Maximum attempts per day due to Telegram API rate limit
const MAX_ATTEMPTS = 7;

// Track attempts in a simple file
const ATTEMPTS_FILE = 'attempts.json';

function loadAttempts() {
  try {
    const data = fs.readFileSync(ATTEMPTS_FILE, 'utf8');
    return JSON.parse(data);
  } catch (e) {
    return { lastReset: new Date().toDateString(), count: 0 };
  }
}

function saveAttempts(attempts) {
  fs.writeFileSync(ATTEMPTS_FILE, JSON.stringify(attempts), 'utf8');
}

async function extractCookies() {
  const attempts = loadAttempts();
  const today = new Date().toDateString();

  // Reset counter if new day
  if (attempts.lastReset !== today) {
    attempts.lastReset = today;
    attempts.count = 0;
  }

  // Check if we've hit the daily limit
  if (attempts.count >= MAX_ATTEMPTS) {
    console.log(`[LIMIT] Daily quota reached (${attempts.count}/${MAX_ATTEMPTS}) extractions. Exiting.`);
    return;
  }

  attempts.count++;
  saveAttempts(attempts);
  console.log `[RUN] Attempt ${attempts.count} of ${MAX_ATTEMPTS} for today`);

  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext();
  const page = await context.newPage();

  try {
    // Navigate to the Telegram bot
    console.log('[NAVIGATE] Going to Telegram bot page...');
    await page.goto('https://web.telegram.org/k/#@skystoreautobot', {
      waitUntil: 'domcontentloaded',
    });

    // Wait for the bot interface to load
    await page.waitForSelector('text=📥', { timeout: 15000 });
    console.log('[INTERACT] Bot interface loaded, clicking /start...');

    // Click /start button - try up to 3 times
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        await page.click('text=📥');
        await page.waitForTimeout(2000);
        break;
      } catch (e) {
        if (attempt === 2) throw new Error('Failed to click /start button');
      }
    }

    // Wait for start interaction
    await page.waitForTimeout(3000);

    // Click Garansi Netflix button (with retry)
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        await page.click('text=Garansi Netflix', { timeout: 10000 });
        break;
      } catch (e) {
        if (attempt === 2) throw new Error('Failed to click Garansi Netflix');
        await page.waitForTimeout(1000);
      }
    }

    // Wait for the next screen
    await page.waitForTimeout(2000);

    // Click Ganti Cookie NETFLIX15 (with retry)
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        await page.click('text=Ganti Cookie NETFLIX15', { timeout: 10000 });
        break;
      } catch (e) {
        if (attempt === 2) throw new Error('Failed to click Ganti Cookie NETFLIX15');
        await page.waitForTimeout(1000);
      }
    }

    // Wait for cookie extraction
    await page.waitForTimeout(3000);

    // Extract cookies from the page
    const cookies = await context.cookies();
    console.log(`[EXTRACT] Extracted ${cookies.length} cookies`);

    // Filter and format NetflixId cookies like existing format
    const netflixCookies = cookies.filter(c => c.name === 'NetflixId');
    console.log(`[FILTER] Found ${netflixCookies.length} NetflixId cookies`);

    // Format cookies in existing format
    let formattedContent = '';
    netflixCookies.forEach((cookie, index) => {
      // URL-encode the value like existing format
      const encodedValue = encodeURIComponent(cookie.value).replace(/%20/g, '+');
      formattedContent += `NetflixId=${encodedValue}\n`;
      if (index < netflixCookies.length - 1) {
        formattedContent += '\n'; // Blank line between entries
      }
    });

    // Save to cookies.txt
    fs.writeFileSync('cookies.txt', formattedContent, 'utf8');
    console.log('[SAVE] Saved cookies to cookies.txt');

    // Git commit and push
    console.log('[GIT] Adding cookies.txt to git...');
    await git.add(['cookies.txt']);

    const date = new Date();
    await git.commit(`Auto-extract Netflix cookies - attempt #${attempts.count} - ${date.toLocaleString()}`, [
      '--allow-empty',
    ]);

    // Push to GitHub
    await git.push('origin', 'main', [], (err) => {
      if (err) {
        console.error('[GIT] Push error:', err.message);
        // Try force push
        git.push('origin', 'main', ['--force']).catch(e => {
          console.error('[GIT] Final push error:', e.message);
        });
      } else {
        console.log('[GIT] Successfully pushed to GitHub');
      }
    });

    console.log('[COMPLETE] Cookie extraction run finished successfully');

  } catch (error) {
    console.error(`[ERROR] Failed on attempt ${attempts.count}:`, error.message);
    // Still push the attempt status
    try {
      await git.add(['cookies.txt', ATTEMPTS_FILE]);
      const date = new Date();
      await git.commit(`Failed extraction attempt #${attempts.count} - ${date.toLocaleString()}`, [
        '--allow-empty',
      ]);
      await git.push('origin', 'main', []);
    } catch (gitErr) {
      console.error('[GIT] Error writing failure status:', gitErr.message);
    }
  } finally {
    await browser.close();
  }
}

// Run the extraction - will be limited to 7 times per day
extractCookies().catch(console.error);

// Set up daily cron (will respect the 7-attempt limit)
const cronJob = cron.schedule('0 9 * * *', () => {
  console.log('[CRON] Daily cookie extraction triggered');
  extractCookies().catch(console.error);
});

// Run immediately on first load
setTimeout(() => {
  console.log('[INIT] Bot initialized - first extraction scheduled');
}, 1000);