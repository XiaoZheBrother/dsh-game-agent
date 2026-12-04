import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const [, , cli, ...options] = process.argv;
process.argv = [process.execPath,cli,...options,readFileSync(0,'utf8')];
const {runCli} = await import(pathToFileURL(cli).href);
await runCli();
