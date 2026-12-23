ansible-jenkins
===============

This role will allow you to install a new Jenkins server from scratch or manage an existing instance.

It assumes the following:

1. You've installed a VM with Ubuntu Xenial (16.04)
2. You're using _`https://github.com/ceph/ceph-sepia-secrets/` as your ansible inventory
3. You've already run the ``ansible_managed`` and ``common`` roles from https://github.com/ceph/ceph-cm-ansible
4. You've already generated github oauth application credentials under the Ceph org

The role is idempotent but it should be noted that the Jenkins service will be restarted when updating or installing plugins.  You will be prompted at the beginning of the playbook run if you're okay with restarting the service.

Security updates
----------------

``tasks/unattended-upgrades.yml`` makes security updates install by themselves without restarting services: needrestart only lists the services that need a restart, and ``unattended-upgrades`` skips every package in ``jenkins_unattended_upgrades_blacklist`` (``defaults/main.yml``), which holds the packages whose upgrade restarts, reloads or replaces a running service.  Those packages, and reboots, are left for a maintenance window.  When a new service is added to the controller, add its package to the list.

To run only these tasks::

    ansible-playbook controller.yml --limit jenkins.ceph.com --tags unattended-upgrades

``jenkins_unattended_upgrades: false`` skips them; it does not undo them.

Initial Installation
--------------------

To set up a new Jenkins server from scratch:

1. ``cd ceph-build/ansible``
2. ``cp examples/controller.yml .``
3. ``ansible-playbook controller.yml --limit="new.jenkins.example.com" --extra-vars="{github_oauth_client: 'foo',github_oauth_secret: 'bar'}"``
4. Continue with https://github.com/ceph/ceph-sepia-secrets/blob/main/jenkins-controller.rst

Configuration as Code
---------------------

The Jenkins Configuration as Code (JCasC) files of a controller are in the secrets repository, in ``ansible/secrets/jenkins-casc/<controller hostname>/*.yaml``.  ``tasks/casc.yml`` installs them in ``/var/lib/jenkins/casc``, removes every other YAML file from that directory and makes it the persistent JCasC source.  A controller without such a directory is left alone.

To apply a change without restarting Jenkins, export ``JENKINS_ADMIN_USER`` and ``JENKINS_ADMIN_TOKEN`` (a Jenkins administrator and their API token) and run only these tasks::

    ansible-playbook controller.yml --limit jenkins.ceph.com --tags casc

Each file is checked by the running Jenkins before it is installed.  Without the two variables the files are installed unchecked and load at the next Jenkins start; a file Jenkins cannot apply, for example one that configures a plugin that is not installed, stops that start.

Removing a file from the secrets repository removes it from the controller, so Jenkins stops applying it.  It does not undo what the file configured: to unset something, commit the empty setting (``libraries: []``) and run the tasks before removing the file.
