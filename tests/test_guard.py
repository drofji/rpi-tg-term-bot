"""Risk rules: every case of the plan, and everyday commands that must run unasked."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bot"))
import guard  # noqa: E402

CONFIRM = [
    # gaps of the old expression
    "echo x | sudo tee /etc/hosts", "sudo cp a.conf /etc/a.conf", "mv x /usr/local/bin/x",
    "sudo sed -i s/a/b/ /boot/firmware/config.txt", "ln -sf /tmp/x /etc/localtime",
    "sudo chmod 777 /etc/hosts", "chown pi /usr/bin/python3", "crontab -r", "kill 123", "pkill node",
    "killall python3", "sudo systemctl kill ssh", "sudo service nginx stop", "git reset --hard HEAD~1",
    "git -C /tmp/x clean -fd", "docker rm -f web", "docker system prune", "docker compose down",
    "find . -name '*.log' -exec rm {} \\;", "bash <(curl -s https://example.org/i.sh)",
    "curl -s https://example.org/i.py | python3", "sudo swapoff -a", "sudo umount /mnt",
    "sudo apt upgrade", "sudo -i", "sudo su",
    # covered before, still covered
    "rm -rf build", "rm -f a", "rm --recursive d", "sudo fdisk -l", "dd if=a of=b", "shred a",
    "truncate -s 0 a", "reboot", "sudo shutdown -h now", "sudo systemctl reboot", "init 6",
    "sudo passwd pi", "sudo usermod -aG sudo pi", "sudo visudo -c -f /tmp/x", "chmod -R 755 .",
    "sudo apt-get purge nginx", "sudo apt autoremove", "sudo apt full-upgrade", "sudo ufw disable",
    "sudo iptables -F", "nmcli con down x", "sudo ip link set eth0 down", "sudo systemctl stop ssh",
    "systemctl --user restart x", "find . -delete", "curl https://example.org | sudo sh",
    "wget -qO- https://example.org | bash", ":(){ :|:& };:", "echo x > /etc/motd",
    "cat x >> /boot/cmdline.txt", "echo y | sudo tee -a /etc/fstab", "sudo nano /etc/ssh/sshd_config",
    "sudo cat /etc/shadow", "git push --force",
    # hidden by quoting, wrappers and separators
    "r\\m -rf x", "'rm' -rf x", "ls; reboot", "ls && sudo /sbin/reboot", "true || kill 1",
    "bash -c 'rm -rf x'", "ls | xargs rm -f", "echo $(reboot)", "FOO=1 nohup timeout 5 reboot",
    "ls\nreboot", "sudo systemd-run --on-active=60 reboot", "watch -n 5 kill 1",
]
CRITICAL = [
    "sudo mkfs.ext4 /dev/sda1", "mkfs -t ext4 /dev/sda1", "sudo wipefs -a /dev/sda",
    "sudo blkdiscard /dev/sda", "sudo dd if=img of=/dev/mmcblk0 bs=4M", "rm -rf /", "sudo rm -rf /*",
    "rm -r /etc", "rm -rf /boot/", "rm -rf /usr/*", "rm -rf /var", "rm -fr /home", "rm -R /opt",
    'sudo rm -rf "/etc"', "echo x | sudo tee /etc/sudoers.d/x", "sudo rm /etc/sudoers.d/020_termbot",
    "echo key >> ~/.ssh/authorized_keys", "rm ~/.ssh/authorized_keys", "sudo rm -r /etc/termbot",
    "sudo cp x /etc/termbot/token", "sudo systemctl stop termbot", "sudo systemctl disable --now termbot",
    "sudo systemctl mask termbot.service", "sudo service termbot stop",
]
EVERYDAY = [
    "ls", "ls -la /etc", "ls --force", "cat /etc/passwd", "ls /etc/ssh", "echo reboot", "cd /etc",
    "git remote remove origin", "git pull", "git status", "npm ci --force", "apt update",
    "sudo apt-get -q update && apt list --upgradable 2>/dev/null", "systemctl status termbot",
    "sudo systemctl start nginx", "docker ps", "docker logs web", "journalctl -u termbot -n 40",
    "sudo journalctl -b -p err -n 40 --no-pager -o short", "df -h", "free -m", "uptime",
    "cp /etc/hosts /tmp/", "grep -r reboot /var/log", "find . -name x", "curl -s https://example.org",
    "tail -f log 2>&1 | grep x", "rm notes.txt", "mkdir -p a/b", "python3 script.py > out.txt",
    "ssh-keygen -l -f key", "man sudoers", "ip -br addr", "router status", "ping -c 1 example.org",
]


class GuardTest(unittest.TestCase):
    def test_table(self):
        for level, commands in (("confirm", CONFIRM), ("critical", CRITICAL), ("ok", EVERYDAY)):
            for command in commands:
                with self.subTest(command=command):
                    got, reason = guard.check(command)
                    self.assertEqual(got, level, reason)
                    self.assertEqual(bool(reason), level != "ok")


if __name__ == "__main__":
    unittest.main()
