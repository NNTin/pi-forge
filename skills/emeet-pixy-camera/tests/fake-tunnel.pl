#!/usr/bin/perl
# Used by fake-bin/ssh: bind 127.0.0.1:PORT, then go to the background with the
# command line "ssh ARGS...", like ssh -f. SIGUSR1 closes the listener but keeps
# the process running (a tunnel that no longer answers).
use strict;
use warnings;
use IO::Socket::INET;
use POSIX qw(setsid);

my $port = shift @ARGV;
my $sock = IO::Socket::INET->new(
    LocalAddr => '127.0.0.1',
    LocalPort => $port,
    Listen    => 5,
    ReuseAddr => 0,
);
unless ($sock) {
    print STDERR "bind [127.0.0.1]:$port: Address already in use\n";
    print STDERR "Could not request local forwarding.\n";
    exit 255;
}

my $pid = fork();
die "fork: $!" unless defined $pid;
exit 0 if $pid;

setsid();
open(STDIN,  '<', '/dev/null');
open(STDOUT, '>', '/dev/null');
open(STDERR, '>', '/dev/null');
$0 = join(' ', 'ssh', @ARGV);

$SIG{USR1} = sub { close($sock); undef $sock; };
$SIG{TERM} = sub { exit 0; };
while (1) {
    if ($sock) {
        my $c = $sock->accept() or next;
        print $c "HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n{\"fake\":true}\n";
        close($c);
    } else {
        sleep 1;
    }
}
