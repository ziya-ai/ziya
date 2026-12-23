/**
 * Run an async function one call at a time.
 *
 * A call made while one is running does not start a second: it asks for one
 * more run after the current one, and every such call shares that run.  The
 * returned promise settles when the last run it asked for has finished, so
 * a caller that awaits it sees state at least as new as its call.
 *
 * For a fetch whose answer is the whole current state (a run snapshot):
 * twenty events in a burst need one request now and one afterwards, not
 * twenty at once, each holding its own copy of the response.
 */
export function singleFlight(fn: () => Promise<void>): () => Promise<void> {
    let running: Promise<void> | null = null;
    let again = false;
    return () => {
        if (running) {
            again = true;
            return running;
        }
        running = (async () => {
            try {
                do {
                    again = false;
                    await fn();
                } while (again);
            } finally {
                running = null;
            }
        })();
        return running;
    };
}
