# MAFFT and trees on the mycohome network

Dikarya can hand MAFFT, IQ-TREE, RAxML-NG and MrBayes to other computers, at first mycomap.com. They
run the same builds as this server with the same settings and seed. When no computer starts a step
within about a second, or anything at all goes wrong, Dikarya does it itself as before. The code is
`app/services/network_compute.py`; `app/services/mycohome_client.py` is a copy of
`client/mycohome_client.py` in the mycohome repository, so change it there.

IQ-TREE gets one thread for DNA alignments with fewer than 300 different columns, where more make it
slower, and otherwise as many as the other computer can spare, at most 4.

Sequence names stay here: the other computers get SEQ000001 and so on.

## Settings

In `/etc/dikarya/dikarya.environment.live`; web and workers read them when they start.

| Setting | Meaning |
|---|---|
| `MYCOHOME_TREES` | `off` (default), `admins` (only trees that belong to an administrator) or `everyone` |
| `MYCOHOME_LANE` | `true` sends full IQ-TREE, RAxML-NG and MrBayes jobs to the `phylo_network` queue. Needs `everyone` and running network workers |
| `EXPECTED_PHYLO_NETWORK_WORKERS` | how many of them the health check expects (default 0) |
| `MYCOHOME_URL` | default `http://127.0.0.1:18470`, the local end of the SSH connection |
| `MYCOHOME_TOKEN_FILE` | default `/etc/mycohome/dikarya.token`. Not in `/etc/dikarya`, which only root can open |

The connection is the user service `mycohome-tunnel` of `tree`. To put the token in place, as root:

    install -d -m 0755 /etc/mycohome
    install -o root -g dikarya -m 0640 /home/tree/.config/mycohome/token /etc/mycohome/dikarya.token

RAxML-NG's model (MOOSE) is chosen on the network too, in the same job as the tree. If no computer
takes that job, MOOSE runs here and the network is asked once more for the tree alone. After a job
that failed there, both run here.

What stays here: small alignments and small Quick Trees, for which sending costs more than it
saves; FastTree and NJ; MrBayes' model selection; RAxML-NG without bootstraps, and its model
selection for proteins; continuing a MrBayes run. A
MrBayes run made on the network leaves no checkpoint, so it is not continued when it has not
converged. It keeps its tree and the usual warning.

## Which computer did it

    grep event=network /var/www/dikarya/var/logs/worker*.log | tail

The job page and `logs/tree_builder.log` say so too.

## Several slow jobs at once

Do this only after `everyone` has worked for a while. As root:

    cp /var/www/dikarya/scripts/dikarya-worker-network@.service /var/www/dikarya/scripts/system-dikarya_network.slice /etc/systemd/system/
    mkdir -p /etc/systemd/system/dikarya-worker-network@.service.d
    cp /etc/systemd/system/dikarya-worker.service.d/hardening.conf /etc/systemd/system/dikarya-worker-network@.service.d/
    install -o dikarya -g dikarya -m 0664 /dev/null /var/www/dikarya/var/logs/worker-network.log
    systemctl daemon-reload
    systemctl enable --now dikarya-worker-network@{1..4}
    systemctl show system-dikarya_network.slice -p MemoryMax -p CPUWeight

Then set `MYCOHOME_LANE=true` and `EXPECTED_PHYLO_NETWORK_WORKERS=4` and restart the web service and
the workers. The memory limit is for all of them together. Nothing that restarts the other workers
restarts these, so after changing Dikarya's code:

    systemctl restart --no-block 'dikarya-worker-network@*'

Each finishes its job first.

## Switching off

`MYCOHOME_TREES=off`, then restart the web service and the workers. Leave the network workers
running until `redis-cli LLEN rq:queue:phylo_network` says 0: they then build the remaining trees
here, one at a time.
