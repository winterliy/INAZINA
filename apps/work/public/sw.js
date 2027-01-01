self.addEventListener('push',e=>{
 const {title,body}=e.data.json();
 e.waitUntil(self.registration.showNotification(title,{body,icon:new URL('icon.svg',self.registration.scope).href}));
});
self.addEventListener('notificationclick',e=>{
 e.notification.close();e.waitUntil(clients.openWindow(new URL('#home',self.registration.scope).href));
});
